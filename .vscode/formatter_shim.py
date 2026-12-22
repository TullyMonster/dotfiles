#!/usr/bin/env python3
"""为 VS Code 提供兼容 chezmoi 模板文件的格式化操作。

chezmoi 在 `.tmpl` 模板文件中用 `{{` 和 `}}` 界定符包裹模板动作，并根据模板数据为同一份文件在不同机器上生成差异化的内容。
但 `{{ ... }}` 的引入将导致对应的格式化器解析失败。

于是，本脚本先把模板动作替换为占位符，交给格式化器处理，再还原动作并校验渲染结果。具体步骤如下：

1. 对于非模板文件的格式化，将参数中的 `@target-path@` （若有）替换为目标文件路径后，直接交给格式化器处理并结束流程。
   对于模板文件，将参数中的 `@target-path@` （若有）替换为目标文件路径（去掉 `.tmpl` 扩展名）后，执行后续步骤；`.chezmoi.toml.tmpl` 原样返回。
2. 根据目标语言，将原文（待格式化模板文件）中的 `{{ ... }}` 全部替换为合法占位符，得到 `masked`；
   交由对应的格式化器处理，得到 `formatted`。
    - 若 `formatted` 与 `masked` 无差异，说明原文已经是格式化后的状态，直接返回原文并结束流程。
3. 将 `formatted` 再次格式化。
    - 若结果与 `formatted` 有差异，说明该格式化器不满足幂等约定。于是，脚本以失败退出，由编辑器保留原文。
4. 将 `formatted` 中的占位符替换为原始的模板动作，得到 `restored`。
    - 若 `restored` 的模板动作与原文的不一致，说明该格式化器重排了内容。于是，脚本以失败退出，由编辑器保留原文。
5. 对于 `.chezmoitemplates` 之外的模板，使用 `chezmoi execute-template` 渲染原文并格式化，得到 `before`；渲染 `restored` 并格式化，得到 `after`。
    - 若 `before` 与 `after` 有差异，说明格式化改变了模板文件的渲染结果。于是，脚本以失败退出，由编辑器保留原文。
    - 若 `before` 与 `after` 无差异，说明格式化没有改变模板文件的渲染结果。于是，用 `restored` 更新原文。
   `.chezmoitemplates` 下的片段模板依赖调用方数据，跳过本步并使用 `restored` 更新原文。
"""

import shutil
import subprocess
import sys
from pathlib import Path

_SOURCE_DIR = Path(__file__).resolve().parent.parent
_PARTIAL_TEMPLATES_DIR = _SOURCE_DIR / '.chezmoitemplates'
_TEMPLATE_SUFFIX = '.tmpl'
_INIT_TEMPLATE = '.chezmoi.toml.tmpl'
_TARGET_PATH = '@target-path@'
_MARKER_PREFIX = '__chezmoi_tmpl_'
_TIMEOUT = 15


class FormatError(Exception):
    """格式化失败，消息可安全写入编辑器日志。"""


def _find_tool(name: str) -> str:
    """查找工具，兼容 VS Code 未继承 shell 环境的情况。"""
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    for directory in (home / '.local/bin', home / '.local/share/mise/shims'):
        found = shutil.which(name, path=str(directory))
        if found:
            return found
    return name


def _run(command: list[str], text: str, failure: str, *, cwd: Path | None = None) -> str:
    """把输入交给工具处理，返回它的 UTF-8 输出。"""
    tool, *args = command
    try:
        result = subprocess.run(
            [_find_tool(tool), *args],
            input=text.encode('utf-8'),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # 工具报错可能带出渲染文件的内容，直接丢弃。
            cwd=cwd,
            timeout=_TIMEOUT,
            check=True,
        )
        return result.stdout.decode('utf-8')
    except subprocess.CalledProcessError:
        raise FormatError(failure) from None
    except subprocess.TimeoutExpired:
        raise FormatError(f'{tool} timed out.') from None
    except FileNotFoundError:
        raise FormatError(f'Could not find {tool}.') from None
    except OSError:
        raise FormatError(f'Could not start {tool}.') from None
    except UnicodeDecodeError:
        raise FormatError(f'{tool} returned output that is not UTF-8.') from None


def _render(text: str) -> str:
    """用当前仓库和本机 chezmoi 数据渲染模板。"""
    return _run(
        ['chezmoi', '--source', str(_SOURCE_DIR), 'execute-template'],
        text,
        'chezmoi could not render the template.',
        cwd=_SOURCE_DIR,
    )


def _quote_after(segment: str, quote: str, string_quotes: str) -> str:
    """返回这段内容结束后仍未闭合的引号；引号状态不跨行。"""
    characters = iter(segment)
    for char in characters:
        if char == '\n':
            quote = ''
        elif quote == '"' and char == '\\':
            if next(characters, None) == '\n':
                quote = ''
        elif char == quote:
            quote = ''
        elif not quote and char in string_quotes:
            quote = char
    return quote


def _action_spans(text: str) -> list[tuple[int, int]]:
    """返回模板动作的起止位置，忽略动作注释与字符串字面量中的定界符。"""
    spans: list[tuple[int, int]] = []
    index = 0
    while (start := text.find('{{', index)) != -1:
        cursor = start + 2
        quote = ''
        while cursor < len(text):
            char = text[cursor]
            if quote:
                if quote != '`' and char == '\\':
                    cursor += 2
                    continue
                if char == quote:
                    quote = ''
            elif char in '`"\'':
                quote = char
            elif char == '/' and text.startswith('/*', cursor):
                comment_end = text.find('*/', cursor + 2)
                if comment_end == -1:
                    cursor = len(text)
                    continue
                cursor = comment_end + 2
                continue
            elif text.startswith('}}', cursor):
                spans.append((start, cursor + 2))
                index = cursor + 2
                break
            cursor += 1
        else:
            break
    return spans


def _actions(text: str) -> list[str]:
    """按出现顺序返回文本中的模板动作。"""
    return [text[start:end] for start, end in _action_spans(text)]


def _is_standalone(text: str, start: int, end: int) -> bool:
    """判断动作是否独占所在行，允许前后只有空白。"""
    line_start = text.rfind('\n', 0, start) + 1
    line_end = text.find('\n', end)
    if line_end == -1:
        line_end = len(text)
    return not text[line_start:start].strip() and not text[end:line_end].strip()


def _mask(text: str, tool: str) -> tuple[str, list[tuple[str, str]]]:
    """替换模板动作，并保留还原所需的原文。"""
    if _MARKER_PREFIX in text:
        raise FormatError('The input already uses the placeholder prefix.')

    comment_prefix = '# '
    match tool:
        case 'jq':
            string_quotes = '"'
            comment_prefix = ''
        case 'taplo':
            string_quotes = '"\''
        case 'shuck':
            string_quotes = ''
        case _:
            raise FormatError(f'{tool} is not supported for templates.')

    replacements: list[tuple[str, str]] = []
    parts: list[str] = []
    position = 0
    quote = ''
    for action_start, action_end in _action_spans(text):
        action = text[action_start:action_end]
        segment = text[position:action_start]
        parts.append(segment)
        if string_quotes:
            quote = _quote_after(segment, quote, string_quotes)

        placeholder = f'{_MARKER_PREFIX}{len(replacements)}__'
        if comment_prefix and _is_standalone(text, action_start, action_end):
            placeholder = f'{comment_prefix}{placeholder}'
        elif string_quotes and not quote:
            placeholder = f'"{placeholder}"'

        parts.append(placeholder)
        replacements.append((placeholder, action))
        position = action_end
    parts.append(text[position:])

    masked = ''.join(parts)
    if '{{' in masked:
        raise FormatError('A template action is incomplete or unsupported.')
    return masked, replacements


def _restore(text: str, replacements: list[tuple[str, str]]) -> str:
    """把每个模板动作放回原位，占位符缺失或重复时报错。"""
    for placeholder, action in replacements:
        if text.count(placeholder) != 1:
            raise FormatError('The formatter changed a placeholder.')
        text = text.replace(placeholder, action, 1)
    if _MARKER_PREFIX in text:
        raise FormatError('The formatter left a placeholder behind.')
    return text


def _format_template(text: str, command: list[str], *, is_partial: bool = False) -> str:
    """格式化模板，并用同一个格式化器校验渲染前后的结果。"""
    tool = Path(command[0]).name
    masked, replacements = _mask(text, tool)
    failure = f'{tool} could not format the template with placeholders.'
    formatted = _run(command, masked, failure)
    if formatted == masked:
        return text
    if _run(command, formatted, failure) != formatted:
        raise FormatError(f'{tool} changes its own output on a second pass.')

    restored = _restore(formatted, replacements)
    if _actions(text) != _actions(restored):
        raise FormatError('The template actions changed.')
    # `.chezmoitemplates` 下的模板依赖调用方传入的数据，不能直接渲染校验。
    if is_partial:
        return restored

    # 占位符长度会影响排版，例如 shell 注释的对齐，所以要比较渲染后的结果。
    failure = f'{tool} could not format the rendered file.'
    before = _run(command, _render(text), failure)
    after = _run(command, _render(restored), failure)
    if before != after:
        raise FormatError('The formatted template changes the rendered file.')
    return restored


def main(argv: list[str]) -> int:
    """读取标准输入，成功时输出格式化结果，失败时返回非零状态。"""
    if len(argv) < 3:
        print(f'Usage: {Path(argv[0]).name} <file> <formatter> [args ...]', file=sys.stderr)
        return 2

    path = Path(argv[1])
    input_bytes = sys.stdin.buffer.read()
    if path.name == _INIT_TEMPLATE:
        sys.stdout.buffer.write(input_bytes)
        return 0

    is_template = path.suffix == _TEMPLATE_SUFFIX
    filename = str(path.with_suffix('') if is_template else path)
    tool, *args = argv[2:]
    command = [tool]
    command.extend(filename if arg == _TARGET_PATH else arg for arg in args)
    try:
        text = input_bytes.decode('utf-8')
        failure = f'{tool} could not format the file.'
        is_partial = path.resolve().is_relative_to(_PARTIAL_TEMPLATES_DIR)
        text = _format_template(text, command, is_partial=is_partial) if is_template else _run(command, text, failure)
    except UnicodeDecodeError:
        reason = 'The input is not UTF-8.'
    except FormatError as exc:
        reason = str(exc)
    else:
        sys.stdout.buffer.write(text.encode('utf-8'))
        return 0

    print(f'Formatting failed: {reason}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
