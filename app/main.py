import sys
import tkinter as tk

from . import __app_name__, __version__
from .config import load_config
from .ui import AssistantUI


def main():
    if "--version" in sys.argv[1:]:
        print(f"{__app_name__} {__version__}")
        return
    config = load_config()
    root = tk.Tk()
    AssistantUI(root, config)
    root.mainloop()


if __name__ == "__main__":
    main()
