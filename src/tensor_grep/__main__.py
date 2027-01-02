import signal
import sys


def _exit_on_signal(signum: int, frame: object) -> None:
    raise SystemExit(2)  # tg's "error or incomplete"


def _clean_up_on_termination() -> None:
    """Only Ctrl-C raises by default; SIGTERM or SIGHUP would end an undo half done."""
    # Servers have nothing to put back, and their stdin reader thread can hold up a normal exit.
    if sys.argv[1:2] in (["mcp"], ["lsp"]) or sys.argv[1:3] == ["session", "serve"]:
        return
    if sys.platform != "win32":
        for number in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) != signal.SIG_IGN:  # nohup stays nohup
                signal.signal(number, _exit_on_signal)


def main() -> None:
    _clean_up_on_termination()

    from tensor_grep.cli.bootstrap import main_entry

    main_entry()


if __name__ == "__main__":
    main()
