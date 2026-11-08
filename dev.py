import sys
import logging
from watchfiles import run_process, PythonFilter

logger = logging.getLogger("grouchibot.dev")

def main():
    print("Starting Grouchibot with hot reloading enabled...")
    print("Watching for file changes (*.py, .env)...\n")
    run_process(
        ".",
        target=f"{sys.executable} bot.py",
        watch_filter=PythonFilter(extra_extensions=(".env",)),
    )

if __name__ == "__main__":
    main()

