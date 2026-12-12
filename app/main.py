import os
import sys

from . import __app_name__, __version__
from .config import ROOT, load_config


def check_for_updates(config):
    """Install any update package waiting in the updates folder (see app/updater.py).

    Runs before the rest of the app is imported, so freshly installed code is what gets
    loaded. Returns a short message for the status bar. If something was installed the
    process restarts itself and does not return. Updating must never stop the app starting,
    so even a broken updater only produces a message.
    """
    try:
        from . import updater
        result = updater.startup(config)
    except Exception as exc:  # noqa: BLE001
        print(f"[update] skipped: {exc}", file=sys.stderr)
        return f"Update check failed: {exc}"
    if result.restart and not os.environ.get("VIVAAI_RESTARTED"):
        os.environ["VIVAAI_RESTARTED"] = "1"  # Safety net: restart at most once per launch.
        os.chdir(ROOT)
        os.execv(sys.executable, [sys.executable, "-m", "app.main", *sys.argv[1:]])
    return result.notice


def main():
    if "--version" in sys.argv[1:]:
        print(f"{__app_name__} {__version__}")
        return
    config = load_config()
    notice = check_for_updates(config)
    # Imported only now, after any update was installed.
    import tkinter as tk
    from .ui import AssistantUI
    root = tk.Tk()
    AssistantUI(root, config, notice=notice)
    root.mainloop()


if __name__ == "__main__":
    main()
