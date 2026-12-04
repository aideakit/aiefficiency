"""A Python call that reads its program from an empty standard input on Windows (observer case 03.12.2026).

On Windows the null device answers isatty() with true. A Claude Code shell call gets that device as standard input, and
so does a here-document with an empty body in Git Bash. Python then takes the empty input for a console, starts its
interactive prompt and waits until the tool timeout: `python3 - <<'EOF'` with nothing before `EOF`, `python3 -`
alone, `python3` with no arguments, or `-i`. Checked on this machine 03.12.2026 with Python 3.13 (base, venv and uv
shims alike); a multi-agent integration exercise lost 120 s per such call (10 calls).

Text only: no files, no processes, no database. Anything this small reader does not follow (command substitution,
blocks, loops, unbalanced quotes) is left alone, so a miss is possible and a false hold is not.
"""

from __future__ import annotations

import re

_PROGRAM = re.compile(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", re.IGNORECASE)
_NULL = {"/dev/null", "nul", "nul:", "\\\\.\\nul", "$null"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_DURATION = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_BASH_KEYWORDS = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac",
                  "function", "select", "{", "}", "[[", "]]", "!", "coproc"}
_PS_KEYWORDS = {"if", "else", "elseif", "foreach", "for", "while", "do", "until", "switch", "function", "filter",
                "try", "catch", "finally", "trap", "param", "begin", "process", "end", "start-job", "invoke-command"}
_SHORT_FLAGS = set("bBdEIOPqsSuvx")


class _Unsupported(Exception):
    """The text uses a construct this reader does not follow."""


def _python_reads_console(args: list[str]) -> bool | None:
    """True when Python, given these arguments, takes its program from standard input or turns interactive;
    False when the program comes from -c, -m or a file; None for an option this reader does not know."""
    interactive = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-":
            return True
        if not arg.startswith("-") or arg == "--":
            return interactive if arg != "--" else None
        if arg.startswith("--"):
            if arg in ("--version", "--help", "--help-env", "--help-xoptions", "--help-all"):
                return False
            if arg == "--check-hash-based-pycs":
                i += 2
                continue
            return None
        for j, flag in enumerate(arg[1:], 1):
            if flag in "cm":
                return interactive
            if flag in "hV?":
                return False
            if flag in "WX":
                if j == len(arg) - 1:
                    i += 1
                break
            if flag == "i":
                interactive = True
            elif flag not in _SHORT_FLAGS:
                return None
        i += 1
    return True


def _program_args(words: list[str], shell: str) -> tuple[str, list[str]] | None:
    """The program and its arguments behind assignments and plain wrappers (`timeout 60`, `time`, `env A=1`)."""
    i = 0
    while i < len(words):
        word = words[i]
        low = word.casefold()
        if shell == "bash" and _ASSIGNMENT.fullmatch(word) or shell == "powershell" and word == "&":
            i += 1
        elif shell == "powershell" and word.startswith("&"):
            return word[1:], words[i + 1:]
        elif low in ("time", "command", "exec", "nohup", "builtin"):
            i += 1
            while i < len(words) and words[i] in ("-p", "--"):
                i += 1
        elif low == "env":
            i += 1
            while i < len(words) and (_ASSIGNMENT.fullmatch(words[i]) or words[i] in ("-i", "--")):
                i += 1
        elif low == "timeout":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in ("-k", "-s") else 1
            if i >= len(words) or not _DURATION.fullmatch(words[i]):
                return None
            i += 1
        else:
            return word, words[i + 1:]
    return None


def _python_hang(words: list[str], shell: str) -> str | None:
    found = _program_args(words, shell)
    if found is None:
        return None
    program, args = found
    if not _PROGRAM.fullmatch(re.split(r"[\\/]", program)[-1]):
        return None
    if not _python_reads_console(args):
        return None
    return " ".join([program, *args[:3]])


# --- Git Bash ------------------------------------------------------------------------------------------------------

_OPERATORS = ("&&", "||", "|&", ";;", "<<<", "<<-", "<<", "<>", "<&", ">&", ">>", ">|", "&>>", "&>", "<", ">", "|",
              ";", "&", "(", ")")


def _bash_tokens(text: str) -> list[tuple[str, str]]:
    """(kind, value) tokens: word, op, newline; a here-document operator is followed by ('body', text)."""
    tokens: list[tuple[str, str]] = []
    pending: list[tuple[int, str, bool]] = []  # token index of the delimiter, delimiter, strip tabs
    i, n = 0, len(text)
    word: list[str] = []
    in_word = False

    def end_word():
        nonlocal in_word
        if in_word:
            tokens.append(("word", "".join(word)))
            word.clear()
            in_word = False

    while i < n:
        ch = text[i]
        if ch in " \t\r":
            end_word()
            i += 1
        elif ch == "\n":
            end_word()
            tokens.append(("newline", "\n"))
            i += 1
            for offset, (index, delimiter, strip) in enumerate(pending):
                lines = []
                while True:
                    if i >= n:
                        raise _Unsupported("here-document without its delimiter")
                    end = text.find("\n", i)
                    line = text[i:] if end < 0 else text[i:end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip else line).rstrip("\r") == delimiter:
                        break
                    lines.append(line)
                # An empty body gives the null device; one blank line is already data (checked 03.12.2026).
                # Each inserted body moves the later delimiters by one token.
                tokens.insert(index + 1 + offset, ("body", "".join(line + "\n" for line in lines)))
            pending = []
        elif ch == "#" and not in_word:
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                word.append(text[i + 1:i + 2])
                in_word = True
                i += 2
        elif ch == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _Unsupported("unbalanced quote")
            word.append(text[i + 1:end])
            in_word = True
            i = end + 1
        elif ch == '"':
            j = i + 1
            part = []
            while j < n and text[j] != '"':
                if text[j] in "`" or text.startswith("$(", j):
                    raise _Unsupported("command substitution")
                if text[j] == "\\" and j + 1 < n and text[j + 1] in '"\\$`\n':
                    part.append(text[j + 1])
                    j += 2
                    continue
                part.append(text[j])
                j += 1
            if j >= n:
                raise _Unsupported("unbalanced quote")
            word.append("".join(part))
            in_word = True
            i = j + 1
        elif ch == "`" or text.startswith("$(", i) or text.startswith("<(", i) or text.startswith(">(", i):
            raise _Unsupported("command or process substitution")
        else:
            op = next((op for op in _OPERATORS if text.startswith(op, i)), None)
            if op is None:
                word.append(ch)
                in_word = True
                i += 1
                continue
            if op in ("(", ")"):
                raise _Unsupported("subshell")
            fd = ""
            if in_word and "".join(word).isdigit() and op[0] in "<>":
                fd = "".join(word)
                word.clear()
                in_word = False
            end_word()
            tokens.append(("op", fd + op))
            i += len(op)
            if op in ("<<", "<<-"):
                while i < n and text[i] in " \t":
                    i += 1
                match = re.match(r"""(['"]?)([A-Za-z_][A-Za-z0-9_]*)\1""", text[i:])
                if not match:
                    raise _Unsupported("here-document delimiter")
                tokens.append(("word", match[2]))
                pending.append((len(tokens) - 1, match[2], op == "<<-"))
                i += match.end()
    end_word()
    if pending:
        raise _Unsupported("here-document without its body")
    return tokens


def _bash_commands(tokens):
    """(words, stdin) of each simple command; stdin is 'pipe', 'null', 'data' or 'console' (inherited)."""
    command: list[tuple[str, str]] = []
    piped = False
    for kind, value in [*tokens, ("newline", "\n")]:
        if kind == "newline" or kind == "op" and value in ("&&", "||", ";", "&", "|", "|&", ";;"):
            if command:
                yield _bash_command(command, piped)
            elif kind == "op" and value not in (";", "&"):
                raise _Unsupported("operator without a command")
            command = []
            piped = kind == "op" and value in ("|", "|&")
        else:
            command.append((kind, value))


def _bash_command(items, piped: bool) -> tuple[list[str], str]:
    words: list[str] = []
    stdin = "pipe" if piped else "console"
    i = 0
    while i < len(items):
        kind, value = items[i]
        if kind == "word":
            words.append(value)
            i += 1
            continue
        if kind != "op":
            raise _Unsupported("unexpected token")
        fd, op = re.fullmatch(r"(\d*)(.+)", value).groups()
        if i + 1 >= len(items) or items[i + 1][0] != "word":
            raise _Unsupported("redirection without a target")
        target = items[i + 1][1]
        i += 2
        reads = op in ("<", "<<", "<<-", "<<<", "<>", "<&") and fd in ("", "0")
        if not reads:
            if op in ("&>", "&>>", ">&", ">", ">>", ">|") or fd not in ("", "0"):
                continue
            raise _Unsupported("redirection")
        if op in ("<<", "<<-"):
            if i >= len(items) or items[i][0] != "body":
                raise _Unsupported("here-document body")
            body = items[i][1]
            i += 1
            stdin = "null" if body == "" else "data"
        elif op == "<":
            stdin = "null" if target.casefold() in _NULL else "data"
        elif op == "<<<":
            stdin = "data"
        else:
            raise _Unsupported("descriptor duplication on standard input")
    if words and words[0].casefold() in _BASH_KEYWORDS:
        raise _Unsupported("compound command")
    return words, stdin


def bash_hang(command: str) -> str | None:
    """The Python call in a Git Bash command that would wait on an empty standard input, or None."""
    try:
        for words, stdin in _bash_commands(_bash_tokens(command)):
            if stdin in ("console", "null") and (call := _python_hang(words, "bash")):
                return call
    except _Unsupported:
        return None
    return None


# --- PowerShell ----------------------------------------------------------------------------------------------------

def _powershell_statements(text: str):
    """Words of each pipeline element with whether it receives a pipe. Blocks, subexpressions and here-strings
    outside a pipe's input are left to the caller as unsupported."""
    words: list[str] = []
    word: list[str] = []
    in_word = False
    piped = False
    i, n = 0, len(text)

    def end_word():
        nonlocal in_word
        if in_word:
            words.append("".join(word))
            word.clear()
            in_word = False

    while i < n:
        ch = text[i]
        if ch in " \t\r":
            end_word()
            i += 1
        elif ch == "#" and not in_word:
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "'":
            j = i + 1
            part = []
            while True:
                if j >= n:
                    raise _Unsupported("unbalanced quote")
                if text[j] == "'" and text.startswith("''", j):
                    part.append("'")
                    j += 2
                elif text[j] == "'":
                    break
                else:
                    part.append(text[j])
                    j += 1
            word.append("".join(part))
            in_word = True
            i = j + 1
        elif ch == '"':
            end = text.find('"', i + 1)
            if end < 0 or "`" in text[i:end] or "$(" in text[i:end]:
                raise _Unsupported("double-quoted text this reader does not expand")
            word.append(text[i + 1:end])
            in_word = True
            i = end + 1
        elif ch in "{}()`@$" and not (ch == "$" and in_word) or text.startswith("$(", i):
            raise _Unsupported("block, subexpression or here-string")
        elif ch == "<":
            raise _Unsupported("input redirection is a parse error in PowerShell")
        elif ch in "|;\n" or text.startswith("&&", i):
            end_word()
            step = 2 if text.startswith(("&&", "||"), i) else 1
            if words:
                yield words, piped
            elif ch == "|" and step == 1:
                raise _Unsupported("pipe without a command")
            piped = ch == "|" and step == 1
            words = []
            i += step
        elif ch == ">" or ch in "0123456789*" and not in_word and text.startswith(">", i + 1):
            end_word()
            j = i + (0 if ch == ">" else 1)
            j += 2 if text.startswith(">>", j) else 1
            if text.startswith("&", j):
                j += 2
            else:
                while j < n and text[j] in " \t":
                    j += 1
                while j < n and text[j] not in " \t\r\n|;":
                    j += 1
            i = j
        else:
            word.append(ch)
            in_word = True
            i += 1
    end_word()
    if words:
        yield words, piped


def powershell_hang(command: str) -> str | None:
    """The Python call in a PowerShell command that would wait on an empty standard input, or None."""
    try:
        for words, piped in _powershell_statements(command):
            if words[0].casefold() in _PS_KEYWORDS:
                return None
            if not piped and (call := _python_hang(words, "powershell")):
                return call
    except _Unsupported:
        return None
    return None


def hang(command: str, shell: str) -> str | None:
    """Dispatch by the shell that runs the text: Claude's `Bash` (Git Bash) or `PowerShell`."""
    if "python" not in command.casefold():
        return None
    if shell == "Bash":
        return bash_hang(command)
    if shell == "PowerShell":
        return powershell_hang(command)
    return None
