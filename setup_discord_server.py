import asyncio
import logging
import os
import sys
from collections.abc import Callable

from dotenv import load_dotenv

from db import (
    DEFAULT_EMBED_COLOR,
    EmbedColor,
    close_mongo_client,
    get_database,
    ping_database,
    upsert_server_config,
)
from db.models import validate_embed_color
from utils.emoji import emoji_comparison_key, normalize_emoji


def _is_valid_discord_id(value: str) -> bool:
    """Returns True if value is a non-empty string of ASCII digits."""
    return bool(value) and value.isascii() and value.isdigit()


def prompt_server_id(*, input_fn: Callable[[str], str] = input) -> str:
    """Prompts until the user enters a valid numeric Discord server ID."""
    while True:
        server_id = input_fn("Discord Server ID: ").strip()
        if _is_valid_discord_id(server_id):
            return server_id
        print("Invalid server ID. Please enter a numeric Discord server ID (digits only).")


def prompt_embed_color(*, input_fn: Callable[[str], str] = input) -> EmbedColor:
    """Displays preset embed colors and prompts the user to select one."""
    colors = list(EmbedColor)
    print("\nAvailable embed colors:")
    for idx, color in enumerate(colors, start=1):
        default_tag = " [default]" if color == DEFAULT_EMBED_COLOR else ""
        print(f"  {idx:>2}. {color.value} (#{color.hex_value:06X}){default_tag}")

    while True:
        raw = input_fn(f"\nSelect embed color (number or name) [{DEFAULT_EMBED_COLOR.value}]: ").strip()
        if not raw:
            return DEFAULT_EMBED_COLOR

        if raw.isascii() and raw.isdigit():
            choice = int(raw)
            if 1 <= choice <= len(colors):
                return colors[choice - 1]
            print(f"Invalid selection '{raw}'. Choose a number between 1 and {len(colors)}.")
            continue

        try:
            return validate_embed_color(raw)
        except ValueError:
            print(f"Invalid color '{raw}'. Enter a number (1-{len(colors)}) or a color name from the list.")


def prompt_admin_role_ids(*, input_fn: Callable[[str], str] = input) -> list[str]:
    """Prompts for comma-separated numeric Discord admin role IDs."""
    while True:
        raw = input_fn("\nAdmin role IDs (comma-separated, leave blank for none): ").strip()
        if not raw:
            return []

        parts = [part.strip() for part in raw.split(",") if part.strip()]
        invalid = [part for part in parts if not _is_valid_discord_id(part)]
        if invalid:
            print(f"Invalid role ID(s): {', '.join(invalid)}. Discord role IDs must contain digits only.")
            continue

        return list(dict.fromkeys(parts))


def _prompt_optional_emoji(
    *,
    prompt_text: str,
    disallowed_emoji: str | None = None,
    disallowed_message: str | None = None,
    input_fn: Callable[[str], str] = input,
) -> str | None:
    """Prompts for an optional standard Unicode emoji, custom emoji ID, or `<:name:id>` tag (blank for none)."""
    while True:
        raw = input_fn(prompt_text).strip()
        if not raw:
            return None
        try:
            parsed = normalize_emoji(raw, field_name="emoji")
        except ValueError:
            print("Invalid emoji. Enter a standard Unicode emoji (e.g. ⭐), a custom emoji ID, or <:name:id>.")
            if raw.startswith(":") and raw.endswith(":") and len(raw) > 2:
                print("Tip: Shortcodes like :star: are not supported—paste the emoji character itself (e.g. ⭐).")
            continue
        if disallowed_emoji is not None and emoji_comparison_key(parsed) == emoji_comparison_key(disallowed_emoji):
            print(disallowed_message or "Emoji must be different from the other configured emoji.")
            continue
        return parsed


def prompt_fame_emoji_id(*, input_fn: Callable[[str], str] = input) -> str | None:
    """Prompts for an optional standard or custom Discord emoji to raise fame via reactions."""
    return _prompt_optional_emoji(
        prompt_text="\nFame emoji (e.g. ⭐, <:name:id>, or custom emoji ID; leave blank for none): ",
        input_fn=input_fn,
    )


def prompt_defame_emoji_id(
    *,
    fame_emoji_id: str | None = None,
    input_fn: Callable[[str], str] = input,
) -> str | None:
    """Prompts for an optional standard or custom Discord emoji to drop fame via reactions."""
    return _prompt_optional_emoji(
        prompt_text="\nDefame emoji (e.g. 👎, <:name:id>, or custom emoji ID; leave blank for none): ",
        disallowed_emoji=fame_emoji_id,
        disallowed_message="Defame emoji cannot be the same as fame emoji.",
        input_fn=input_fn,
    )


async def cli_main(*, input_fn: Callable[[str], str] = input) -> None:
    """Interactive CLI script to create or replace a server configuration in server_configs."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    load_dotenv()

    mongo_uri = os.getenv("MONGODB_URI")
    if not mongo_uri or mongo_uri == "your_mongodb_uri_here":
        print("\n❌ Error: MONGODB_URI is not set in your .env file.")
        print("Please add your MongoDB Atlas connection string to .env, for example:")
        print("MONGODB_URI=mongodb+srv://<username>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority")
        print("MONGODB_DATABASE=grouchibot\n")
        sys.exit(1)

    print("Connecting to MongoDB Atlas...")
    try:
        db = get_database()
        await ping_database(db)
        print(f"Connected successfully to database: '{db.name}'\n")

        server_id = prompt_server_id(input_fn=input_fn)
        embed_color = prompt_embed_color(input_fn=input_fn)
        admin_role_ids = prompt_admin_role_ids(input_fn=input_fn)
        fame_emoji_id = prompt_fame_emoji_id(input_fn=input_fn)
        defame_emoji_id = prompt_defame_emoji_id(fame_emoji_id=fame_emoji_id, input_fn=input_fn)

        config = await upsert_server_config(
            db=db,
            server_id=server_id,
            embed_color=embed_color,
            admin_role_ids=admin_role_ids,
            fame_emoji_id=fame_emoji_id,
            defame_emoji_id=defame_emoji_id,
        )

        roles_display = ", ".join(config.admin_role_ids) if config.admin_role_ids else "(none)"
        fame_emoji_display = config.fame_emoji_id or "(none)"
        defame_emoji_display = config.defame_emoji_id or "(none)"
        print("\nSaved server configuration:")
        print(f"  • Server ID:       {config.server_id}")
        print(f"  • Embed Color:     {config.embed_color.value} (#{config.embed_color.hex_value:06X})")
        print(f"  • Admin Role IDs:  {roles_display}")
        print(f"  • Fame Emoji:      {fame_emoji_display}")
        print(f"  • Defame Emoji:    {defame_emoji_display}")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        sys.exit(1)
    except Exception as exc:
        print(f"\n❌ Failed to save server configuration: {exc}")
        sys.exit(1)
    finally:
        await close_mongo_client()


if __name__ == "__main__":
    asyncio.run(cli_main())
