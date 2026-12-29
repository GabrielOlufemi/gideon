import json
import random
import re
import sys
import time
from gideon.openrouter import chat_stream
from gideon.config import load_config

# scaffolding stuff
from pathlib import Path
from gideon.session_manager import save_session, list_sessions, new_session_path, load_session, load_snapshots, delete_session

# normal config imports
from gideon.config import get_agent_name, get_context_length, get_total_tokens_used, set_total_tokens_used

# color config imports 
from gideon.display import (
    print_error, StreamDisplay, print_edit_diff, print_write_summary, print_context_bar,
    print_tool, print_tool_summary, print_permission,
    print_top_rule, print_info, print_success, print_history, console, COLORS
)

from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.styles import Style as PTKStyle

# tool + model related stuff
from gideon.tools.read_file import read_file
from gideon.tools.write_file import write_file
from gideon.tools.list_directories import list_directories
from gideon.tools.run_bash import run_bash
from gideon.tools.edit_file import apply_edit, edit_file, read_exact
from gideon.tools.grep_search import grep_search
from gideon.tools.read_file_range import read_file_range
from gideon.tools.move_file import move_file
from gideon.tools.find_files import find_files
from gideon.tools.git_context import get_git_context
from gideon.tools_config import get_model, TOOLS, DESTRUCTIVE_TOOLS
from gideon.picker import select_choice
from gideon.exceptions import NetworkError, NoCreditsError, PickerCancelled
from gideon.context import ContextWindow, cap_tool_output, is_context_overflow
from gideon.file_history import FileHistory
import questionary

from gideon.tools.pathsafe import BASE_PATH
from gideon.system_prompt import build_system_prompt, read_memory

# commands stuff
from gideon.commands.config import open_config

STATUS_WORDS = [
    "Thinking", "Juxtaposing", "Reasoning", "Analysing", "Gideon-ing",
    "Scrutinising", "Gideon-ing", "Deconstructing", "Formulating", "Gideon-ing",
    # "Connecting", "Tracing", "Inspecting", "Dissecting", "Evaluating",
]


def _random_status() -> str:
    return f"{random.choice(STATUS_WORDS)}..."


TERMINATE_KEYWORDS = ["quit", "exit", "leave", "/quit", "/exit", "/leave"]
MAX_EMPTY_RETRIES = 2
MAX_CREDIT_WAITS = 3
MAX_CREDIT_WAIT_SECONDS = 60
REDUCED_MAX_TOKENS = 8_000  # reply limit when the full request costs too much
CONSOLE_COMMANDS = ["/commands", "/help", "/config", "/sessions", "/restore", "/delete", "/mode", "/rewind"]


def _line_count(text: str) -> int:
    """Count lines matching standard editor behavior (wc -l style)."""
    if not text:
        return 0
    return text.count("\n") + 1


COMMANDS_TEXT = """\
  [bold]/commands[/bold]                  View all commands
  [bold]/help[/bold]                      Alias for /commands
  [bold]/config[/bold]                    Open config menu
  [bold]/sessions[/bold]                  List all sessions for this project
  [bold]/restore[/bold] [dim]<number>[/dim]          Restore a previous session
  [bold]/delete[/bold] [dim]<number>[/dim]           Delete a session
  [bold]/rewind[/bold]                    Undo a previous message, its replies and its file edits
  [bold]/mode[/bold]                      Select auto or manual mode
  [bold]quit[/bold], [bold]exit[/bold], [bold]leave[/bold]          End the session (or /exit)"""

# tool exec logic
def run_tool(call, always_allowed: list[str], history: FileHistory) -> str:
    """Run a tool call and record the file changes it made for /rewind."""
    try:
        return cap_tool_output(_run_tool(call, always_allowed, history))
    finally:
        history.settle()


def _run_tool(call, always_allowed: list[str], history: FileHistory) -> str:
    name = call["function"]["name"]

    try:
        # Some models send nothing at all for tools without parameters
        arguments = json.loads(call["function"]["arguments"] or "{}")
    except json.JSONDecodeError as e:
        return f"Error: malformed arguments for '{name}' : {e}"
    if not isinstance(arguments, dict):
        return f"Error: arguments for '{name}' must be a JSON object"

    permission_shown = False
    if name in DESTRUCTIVE_TOOLS and name not in always_allowed:
        decision = request_permission(name, arguments)
        if decision == "no":
            return f"Permission denied by user for '{name}'"
        if decision == "always":
            always_allowed.append(name)
        permission_shown = True


    if name == "read_file":
        result = read_file(arguments["path"])
        line_count = _line_count(result) if result and not result.startswith("Error") else 0
        print_tool_summary("read_file", f"{arguments['path']} ({line_count} lines)")
        return result


    if name == "write_file":
        path = arguments["path"]
        content = arguments["content"]
        lines = _line_count(content)

        history.capture(path)
        result = write_file(path, content)
        print_tool_summary("write_file", f"{path} ({lines} lines)")
        return result


    if name == "list_directories":
        result = list_directories(arguments["dir_path"])
        if result.startswith("Error"):
            print_tool_summary("list_directories", f"{arguments['dir_path']} — error")
        else:
            entries = [e for e in result.splitlines() if e != "empty(directory)"]
            print_tool_summary("list_directories", f"{arguments['dir_path']} ({len(entries)} entries)")
        return result

    if name == "run_bash":
        cmd = arguments["command"]
        desc = arguments.get("description")
        if not permission_shown:
            if desc:
                print_tool_summary("run_bash", f"{desc}")
            print_tool_summary("run_bash", cmd)
        history.note(f"shell command: {' '.join(cmd.split())[:80]}")
        result = run_bash(cmd)
        return result

    if name == "edit_file":
        path = arguments["path"]
        print_tool_summary("edit_file", path)
        old_string = arguments["old_string"]
        new_string = arguments["new_string"]
        replace_all = arguments.get("replace_all", False)

        history.capture(path)

        # Capture old content for diff display
        old_content = _read_file_content(path)

        result = edit_file(path, old_string, new_string, replace_all)

        # Show the diff, unless the permission prompt already did
        if result.startswith("Success") and old_content is not None and not permission_shown:
            print_edit_diff(path, old_content, apply_edit(old_content, old_string, new_string, replace_all)[0])

        return result

    if name == "grep_search":
        print_tool_summary("grep_search", f"{arguments['pattern']}")
        result = grep_search(
            arguments["pattern"],
            arguments.get("path", "."),
            arguments.get("case_sensitive", True)
        )
        match_count = len(result.splitlines()) if result and not result.startswith(("No matches", "No files")) and not result.startswith("Error") else 0
        if match_count:
            print_tool_summary("grep_search", f"{match_count} matches")
        return result

    if name == "read_file_range":
        path = arguments["path"]
        start_line = arguments.get("start_line", 1)
        end_line = arguments.get("end_line", None)
        result = read_file_range(path, start_line, end_line)
        line_count = _line_count(result) if result and not result.startswith("Error") else 0
        print_tool_summary("read_file_range", f"{path} (lines {start_line}-{end_line or 'end'}, {line_count} lines)")
        return result

    if name == "move_file":
        source = arguments["source"]
        destination = arguments["destination"]
        history.capture_move(source, destination)
        result = move_file(source, destination)
        print_tool_summary("move_file", f"{source} -> {destination}")
        return result

    if name == "find_files":
        pattern = arguments["pattern"]
        search_path = arguments.get("path", ".")
        result = find_files(pattern, search_path)
        match_count = len(result.splitlines()) if result and not result.startswith(("No matches", "No files")) and not result.startswith("Error") else 0
        print_tool_summary("find_files", f"pattern: '{pattern}' ({match_count} matches)")
        return result

    if name == "get_git_context":
        result = get_git_context()
        line_count = _line_count(result) if result else 0
        print_tool_summary("get_git_context", f"{line_count} lines")
        return result

    return f"Error: unknown tool '{name}'"


def _read_file_content(path: str) -> str | None:
    """Read a file's current content for diff display. Returns None if not found."""
    target = (BASE_PATH / path).resolve()
    try:
        return read_exact(target) if target.exists() else None
    except Exception:
        return None


# permission request logic
def request_permission(name: str, arguments: dict[str, str]) -> str:

    # Show diff before the permission prompt
    if name == "write_file":
        path = arguments.get("path", "")
        old_content = _read_file_content(path)
        new_content = arguments.get("content", "")
        line_count = _line_count(new_content) if new_content else 0
        print_write_summary(path, (BASE_PATH / path).exists(), line_count)
        print_edit_diff(path, old_content, new_content)

    if name == "edit_file":
        path = arguments.get("path", "")
        old_string = arguments.get("old_string", "")
        new_string = arguments.get("new_string", "")
        old_content = _read_file_content(path)
        if old_content and old_string and old_string != new_string:
            replace_all = arguments.get("replace_all", False)
            print_edit_diff(path, old_content, apply_edit(old_content, old_string, new_string, replace_all)[0])

    description = None
    if name == "write_file":
        details = f"path: {arguments.get('path')}"
    elif name == "edit_file":
        details = f"path: {arguments.get('path')}"
    elif name == "run_bash":
        description = arguments.get("description")
        details = f"command: {arguments.get('command', '')}"
    elif name == "move_file":
        details = f"source: {arguments.get('source')}\ndestination: {arguments.get('destination')}"
    else:
        details = f"arguments: {arguments}"

    allow_always = name != "run_bash"

    if allow_always:
        choices = [
            questionary.Choice(title="Allow once", value="yes"),
            questionary.Choice(title="Always allow", value="always"),
            questionary.Choice(title="Deny", value="no"),
        ]
    else:
        choices = [
            questionary.Choice(title="Allow once", value="yes"),
            questionary.Choice(title="Deny", value="no"),
        ]

    print_permission(name, details, description)

    try:
        return select_choice("Choose an action:", choices)
    except PickerCancelled:
        print_error("Cancelled, denying by default")
        return "no"

def _one_line(text: str, limit: int = 40) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + "..." if len(text) > limit else text


def _rewind(context: list[dict], history: FileHistory) -> tuple[list[dict], str] | None:
    """Pick a message and go back to just before it was sent.

    Returns (remaining context, the message's text), or None if cancelled.
    """
    choices = [
        questionary.Choice(title=_one_line(msg.get("content") or ""), value=i)
        for i, msg in enumerate(context) if msg.get("role") == "user"
    ][::-1]
    if not choices:
        print_error("Nothing to rewind yet.")
        return None

    try:
        picked = select_choice("Rewind to before which message?", choices)
        skip = history.changed_since(picked)
        if skip:
            print_info(["These files changed after Gideon last touched them:"] + [f"  {p}" for p in skip])
            overwrite = select_choice("Restore them anyway?", [
                questionary.Choice(title="Leave those files as they are", value=False),
                questionary.Choice(title="Restore them, losing the later changes", value=True),
            ])
            if overwrite:
                skip = []
    except PickerCancelled:
        print_error("Cancelled. Nothing was changed.")
        return None

    notes = history.notes_since(picked)
    restored, errors = history.rewind(picked, skip)
    if restored:
        print_tool(f"Restored {len(restored)} file(s): {', '.join(restored[:10])}{', ...' if len(restored) > 10 else ''}")
    for error in errors:
        print_error(f"Failed to restore {error}")
    if notes:
        print_error("Rewind can't undo these. Check them yourself if they changed files:")
        for note in notes:
            print_tool(f"  {note}")

    return context[:picked], context[picked].get("content") or ""


def run_loop(context: list[dict], session_path: Path, session_dir: Path, auto_mode: bool = False) -> None:
    model = get_model()
    api_key = load_config()["openrouter_api_key"]
    history = FileHistory(load_snapshots(session_path))
    window = ContextWindow(TOOLS)
    draft = ""  # text to put back in the input box
    always_allowed: list[str] = []

    if auto_mode:
        always_allowed = list(DESTRUCTIVE_TOOLS)

    # Build prompt_toolkit session — single-line input keeps the UI clean
    # when pasting large blocks. Pasted content is captured entirely but
    # only the first line shows in the prompt area — "Pasted +X lines"
    # below tells you how much was actually submitted.
    kb = KeyBindings()

    @kb.add("enter")
    def _(event):
        """Enter submits the input."""
        event.current_buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _(event):
        """Alt+Enter inserts a newline."""
        event.current_buffer.insert_text("\n")

    @kb.add("escape")
    def _(event):
        """Escape cancels the current input."""
        event.app.exit(exception=KeyboardInterrupt())

    newline_hint = "option+enter" if sys.platform == "darwin" else "alt+enter"

    ptk_style = PTKStyle([
        ("bottom-toolbar", "bg:default fg:#888888 noreverse"),
    ])

    def _make_toolbar() -> FormattedText:
        left = f"  {newline_hint} for newline     ctrl+c to cancel"
        right = "/commands"
        padding = max(2, console.width - len(left) - len(right))
        return FormattedText([
            ("fg:#888888", "\u2500" * console.width),
            ("", "\n"),
            ("", left),
            ("", " " * padding),
            ("bold fg:#239054", right),
        ])

    prompt_session = PromptSession(
        "> ",
        key_bindings=kb,
        multiline=True,
        history=None,
        enable_history_search=False,
        mouse_support=False,
        bottom_toolbar=_make_toolbar,
        style=ptk_style,
    )

    while True:

        print_top_rule()

        try:
            user_input = prompt_session.prompt(default=draft)
            draft = ""
            # Clean up control characters from pasted input
            user_input = user_input.replace("\t", "    ").replace("\r", "")
        except EOFError:
            break  # Ctrl+D, or input was closed: looping would never end
        except KeyboardInterrupt:
            draft = ""
            print()
            console.print("   Cancelled. Type quit/exit/leave to end the session.", style=COLORS["tool_detail"])
            continue

        line_count = len(user_input.splitlines())
        if line_count > 1:
            console.print(f"   [Pasted +{line_count} lines]", style=COLORS["tool_detail"])
        console.print("   Ctrl+C to interrupt", style=COLORS["tool_detail"])

        # check if input is a console command
        cmd_parts = user_input.strip().split()
        cmd = cmd_parts[0].lower() if cmd_parts else ""

        # Only the bare word quits, so "leave the tests alone" is a normal message
        if user_input.strip().lower() in TERMINATE_KEYWORDS:
            break

        if cmd in CONSOLE_COMMANDS:

            if cmd == "/commands" or cmd == "/help":
                console.print()
                for line in COMMANDS_TEXT.splitlines():
                    console.print(f"   {line}")
                console.print()
                continue

            if cmd == "/config":
                open_config()
                if get_model() != model:
                    window = ContextWindow(TOOLS)  # token estimates are per model
                model = get_model()
                api_key = load_config()["openrouter_api_key"]
                continue

            if cmd == "/sessions":
                sessions = list_sessions(session_dir)
                if not sessions:
                    print_info(["No sessions for this project."])
                else:
                    lines = []
                    for i, s in enumerate(sessions, start=1):
                        lines.append(f"{i}. {s['display']}")
                    print_info(lines)
                continue

            if cmd == "/restore":
                if len(cmd_parts) < 2:
                    sessions = list_sessions(session_dir)
                    if not sessions:
                        print_error("No sessions to restore.")
                        continue
                    lines = []
                    for i, s in enumerate(sessions, start=1):
                        lines.append(f"{i}. {s['display']}")
                    print_info(["Usage: /restore <number>"] + lines)
                    continue
                try:
                    session_num = int(cmd_parts[1])
                except ValueError:
                    print_error("Usage: /restore <number>. Use /sessions to list them.")
                    continue

                sessions = list_sessions(session_dir)
                if session_num < 1 or session_num > len(sessions):
                    print_error(f"Session {session_num} not found. Use /sessions to list them.")
                    continue

                target = sessions[session_num - 1]
                try:
                    context = load_session(target["path"])
                except RuntimeError as e:
                    print_error(str(e))
                    continue
                history = FileHistory(load_snapshots(target["path"]))
                session_path = new_session_path(session_dir)
                print_history(context)
                print_success(f"Restored from {target['display']} in a new session.")
                continue

            if cmd == "/delete":
                if len(cmd_parts) < 2:
                    sessions = list_sessions(session_dir)
                    if not sessions:
                        print_error("No sessions to delete.")
                        continue
                    lines = []
                    for i, s in enumerate(sessions, start=1):
                        lines.append(f"{i}. {s['display']}")
                    print_info(["Usage: /delete <number>"] + lines)
                    continue
                try:
                    session_num = int(cmd_parts[1])
                except ValueError:
                    print_error("Usage: /delete <number>. Use /sessions to list them.")
                    continue

                sessions = list_sessions(session_dir)
                if session_num < 1 or session_num > len(sessions):
                    print_error(f"Session {session_num} not found. Use /sessions to list them.")
                    continue

                target = sessions[session_num - 1]
                try:
                    delete_session(target["path"])
                except RuntimeError as e:
                    print_error(str(e))
                    continue
                print_success(f"Deleted session from {target['display']}.")
                continue

            if cmd == "/mode":
                current = "auto" if auto_mode else "manual"
                choices = [
                    questionary.Choice(title="Auto mode" + (" \u2713" if auto_mode else ""), value=True),
                    questionary.Choice(title="Manual mode" + (" \u2713" if not auto_mode else ""), value=False),
                ]
                try:
                    picked = select_choice(f"Select mode (currently: {current}):", choices)
                except PickerCancelled:
                    print_error("Cancelled.")
                    continue
                if picked == auto_mode:
                    print_info(["No change — already in that mode."])
                    continue
                auto_mode = picked
                always_allowed = list(DESTRUCTIVE_TOOLS) if auto_mode else []
                mode_label = "auto" if auto_mode else "manual"
                print_success(f"Switched to {mode_label} mode.")
                continue

            if cmd == "/rewind":
                result = _rewind(context, history)
                if result is None:
                    continue
                context, draft = result
                try:
                    save_session(session_path, context, model, auto_mode,
                                 file_snapshots=history.entries)
                except RuntimeError as e:
                    print_error(str(e))
                print_success("Rewound. Your message is back in the input box to edit or resend.")
                continue


        # check if input is empty
        if user_input.strip().lower() == "":
            # error print
            print_error("Type in something big dawg")
            continue

        # start of a turn
        turn_start = len(context)
        history.begin_turn(turn_start)
        context.append({"role": "user", "content": user_input})

        try:
            _run_turn(context, model, api_key, always_allowed, history, window, auto_mode,
                      save=lambda: save_session(session_path, context, model, auto_mode,
                                                file_snapshots=history.entries))
        except KeyboardInterrupt:
            print_error("Cancelled.")
        except Exception as e:
            print_error(f"Error: {e}")

        if len(context) == turn_start + 1:
            # Nothing came of it. Take the message back out so it can be resent
            # without leaving two user messages in a row.
            draft = context.pop()["content"]
            continue

        if context[-1]["role"] != "assistant":
            context.append({"role": "assistant", "content": "[Turn interrupted before I finished.]"})
        try:
            save_session(session_path, context, model, auto_mode, file_snapshots=history.entries)
        except RuntimeError as e:
            print_error(str(e))


def _request(context: list[dict], model: str, api_key: str, window: ContextWindow) -> dict | None:
    """Stream one model reply. If interrupted, keeps the text received so far."""
    system_message = {"role": "system", "content": build_system_prompt(
        get_agent_name(), TOOLS, DESTRUCTIVE_TOOLS, read_memory(), get_git_context())}

    shrink = False
    credit_waits = 0
    max_tokens = None
    while True:
        messages, trimmed = window.prepare(system_message, context, get_context_length(), shrink)
        if trimmed:
            print_tool("Context is nearly full, so older messages or tool output were left out of this request.")

        display = StreamDisplay(status=_random_status())
        final_message = None
        try:
            for chunk in chat_stream(messages, model, api_key, TOOLS, max_tokens=max_tokens):
                if isinstance(chunk, str):
                    display.update(chunk)
                else:
                    final_message = chunk
            if max_tokens and final_message and final_message.get("finish_reason") == "length":
                display.finalize()
                print_error("The reply was cut off by the reduced length limit. Add credits to lift it.")
            return final_message
        except NoCreditsError as e:
            display.finalize()
            if not display.content:
                if e.retry_after and credit_waits < MAX_CREDIT_WAITS:
                    credit_waits += 1
                    wait = min(e.retry_after, MAX_CREDIT_WAIT_SECONDS)
                    print_tool(f"Waiting {wait:.0f}s for earlier requests to settle on OpenRouter "
                               f"(attempt {credit_waits} of {MAX_CREDIT_WAITS})...")
                    time.sleep(wait)
                    continue
                if e.too_expensive and not max_tokens:
                    max_tokens = REDUCED_MAX_TOKENS
                    print_tool(f"Too expensive for your balance, retrying with replies limited to {max_tokens:,} tokens.")
                    continue
            _keep_partial(context, display.content)
            raise
        except NetworkError as e:
            # Our estimate was too low: retry once with a much smaller request
            if is_context_overflow(e) and not shrink and not display.content:
                shrink = True
                continue
            _keep_partial(context, display.content)
            raise
        except BaseException:
            _keep_partial(context, display.content)
            raise
        finally:
            display.finalize()


def _keep_partial(context: list[dict], text: str) -> None:
    if text.strip():
        context.append({"role": "assistant", "content": f"{text}\n\n[Reply interrupted]"})


def _run_turn(context: list[dict], model: str, api_key: str, always_allowed: list[str],
              history: FileHistory, window: ContextWindow, auto_mode: bool, save) -> None:
    """Call the model and run its tools until it gives a final reply.

    Appends to context as it goes. Ctrl+C raises KeyboardInterrupt, always
    leaving every tool call in context with a result.
    """
    empty_replies = 0

    while True:
        message = _request(context, model, api_key, window) or {}

        usage = message.get("usage")
        if usage:
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
            window.record_usage(prompt_tokens)
            set_total_tokens_used(get_total_tokens_used() + prompt_tokens + completion_tokens)

        tool_calls = message.get("tool_calls")
        reply_text = message.get("content") or ""

        if tool_calls:
            empty_replies = 0
            context.append({"role": "assistant", "content": message.get("content"), "tool_calls": tool_calls})
            interrupted = False
            for call in tool_calls:
                if interrupted:
                    result = "Not run: the user interrupted the turn."
                else:
                    try:
                        result = run_tool(call, always_allowed, history)
                    except KeyboardInterrupt:
                        interrupted = True
                        result = "Interrupted by the user before it finished."
                    except Exception as e:
                        result = f"Error: {e}"
                context.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            save()  # files may have changed, so don't wait for the final reply
            if interrupted:
                raise KeyboardInterrupt

        elif not reply_text.strip():
            empty_replies += 1
            if empty_replies > MAX_EMPTY_RETRIES:
                print_error("The model keeps returning empty responses. Try again or switch models with /config.")
                return
            print_error("Received empty response from model. Retrying...")
            continue

        else:
            # Strip horizontal rules that models sometimes inject despite instructions
            reply_text = re.sub(r'^[ \t]*[-*_]{3,}\s*$', '', reply_text, flags=re.MULTILINE)
            reply_text = re.sub(r'^[ \t]*(-\s+){2,}-?\s*$', '', reply_text, flags=re.MULTILINE)
            reply_text = re.sub(r'\n{3,}', '\n\n', reply_text)  # collapse excessive blank lines
            context.append({"role": "assistant", "content": reply_text})

        if usage:
            print_context_bar(prompt_tokens, completion_tokens, get_context_length(), auto_mode)

        if not tool_calls:
            return
