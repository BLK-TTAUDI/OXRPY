"""Helpers that build and check command text, so ``api.ban("user", "RDM", "7d")`` sends
``ban user RDM 7d``.

Every helper checks its arguments before anything is sent (a bad duration or team raises
``ValueError`` straight away) and, by default, raises :class:`~oxrpy.CommandFailedError` if the
server says the command didn't work. Pass ``check=False`` to get the result back instead.

With :class:`~oxrpy.AsyncOxfordAPI` every helper returns a coroutine: ``await api.kick(...)``.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Union

TEAMS = ("Civilian", "Police", "Ambulance", "Highways", "Fire")
#: Dispatch can be sent announcements, but players can't be put on it.
ANNOUNCE_TEAMS = (*TEAMS, "Dispatch")
EMERGENCY_TEAMS = ("Police", "Ambulance", "Fire", "Highways")
WEATHER = ("Clear", "Rain", "Snow", "Thunderstorm")
TOOLS = ("megaphone", "firestarter", "lectern", "flag", "staffcuffs")
#: The most items ``map place``, ``map move`` and ``map remove`` take at once.
MAX_MAP_ITEMS = 500
ALERT_STYLES = {"normal": "alert", "yellow": "yellowalert", "red": "redalert"}
#: What ``restrict_item`` and ``unrestrict_item`` work on: the game's own items.
RESTRICT_KINDS = ("vehicle", "weapon", "uniform", "sign", "loadable", "trailer")
#: Your own lists that ``list_custom``, ``add_custom`` and the rest change an item at a time.
CUSTOM_LISTS = ("vehicles", "signs", "cards", "uniforms", "channels", "tags", "thumbnails")
#: The lists whose items are plain text or a number rather than a dict: they can't be edited.
PLAIN_LISTS = ("tags", "thumbnails")
#: Custom items that can be shared with another server.
SHARE_KINDS = ("vehicle", "uniform", "sign")
#: The most settings ``set_settings`` changes at once.
MAX_SETTINGS = 40

_DURATION = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?$", re.IGNORECASE)
_MAX_BAN_MINUTES = 3653 * 24 * 60  # "up to 10 years"; the server has the final say

Target = Union[str, int]


def _target(value: Target, what: str = "player") -> str:
    """A single name, user ID or keyword like ``all`` / ``team:Police``: no spaces."""
    text = str(value).strip()
    if text.startswith("@"):
        text = text[1:]
    if not text or any(ch.isspace() for ch in text):
        raise ValueError(f"{what} must be one username, display name or user ID, got {value!r}")
    return text


def _text(value: Any, what: str, max_len: Optional[int] = None) -> str:
    """Free text: the rest of the line. Newlines and runs of spaces become one space."""
    text = " ".join(str(value).split())
    if not text:
        raise ValueError(f"{what} can't be empty")
    if max_len is not None and len(text) > max_len:
        raise ValueError(f"{what} is {len(text)} characters; the most is {max_len}")
    return text


def _choice(value: str, options: Iterable[str], what: str) -> str:
    options = tuple(options)
    for option in options:
        if str(value).strip().lower() == option.lower():
            return option
    raise ValueError(f"{what} must be one of {', '.join(options)}, got {value!r}")


def _int_range(value: Any, low: int, high: int, what: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a whole number, got {value!r}") from None
    if number != value and not isinstance(value, str):
        raise ValueError(f"{what} must be a whole number, got {value!r}")
    if not low <= number <= high:
        raise ValueError(f"{what} must be from {low} to {high}, got {number}")
    return number


def _number(value: Any, what: str) -> str:
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number, got {value!r}") from None


def _slot(value: Target) -> str:
    """A map save: its number in the list, its Id, or its name (quoted if it has spaces)."""
    text = _text(value, "slot")
    if " " not in text:
        return text
    if '"' in text:
        raise ValueError(f"A name with quotes in it can't be sent; use the save's Id instead: {value!r}")
    return f'"{text}"'


def _json(value: Any, what: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} can't be sent as JSON: {exc}") from None


def _object(value: Any, what: str) -> str:
    """A dict, sent as JSON."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a dict, got {value!r}")
    return _json(dict(value), what)


def _names(values: Sequence[Target], what: str) -> str:
    """A list of names or Ids, highest first, sent as JSON."""
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence) or not values:
        raise ValueError(f"{what} must be a list of names or Ids, highest first, got {values!r}")
    return _json([_text(value, what) for value in values], what)


def _which(value: Target, what: str = "item") -> str:
    """One item of a custom list: its name, its Id, or a whole number for its position (``#1``)."""
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a name, an Id or a position, got {value!r}")
    if isinstance(value, int):
        return f"#{_int_range(value, 1, 10 ** 6, what)}"
    return _text(value, what)


def _map_items(items: Iterable[Mapping[str, Any]], *needed: str) -> str:
    """Up to 500 items as JSON, checked for the fields they must have."""
    items = [items] if isinstance(items, Mapping) else list(items)
    if not 1 <= len(items) <= MAX_MAP_ITEMS:
        raise ValueError(f"items must have from 1 to {MAX_MAP_ITEMS} items in it, got {len(items)}")
    for item in items:
        missing = [key for key in needed if not isinstance(item, Mapping) or item.get(key) is None]
        if missing:
            raise ValueError(f"Every item needs {', '.join(needed)}; {', '.join(missing)} missing from {item!r}")
    return _json(items, "items")


def format_duration(duration: Union[str, int, timedelta, None]) -> str:
    """Turn ``"7d"``, ``"1d12h"``, ``timedelta(hours=12)`` or a number of seconds into the
    ``ban`` command's duration. ``None`` or ``"permanent"`` gives ``"permanent"``."""
    if duration is None:
        return "permanent"
    if isinstance(duration, timedelta):
        minutes = int(duration.total_seconds() // 60)
    elif isinstance(duration, (int, float)) and not isinstance(duration, bool):
        minutes = int(duration // 60)
    else:
        text = str(duration).strip().lower().replace(" ", "")
        if text == "permanent":
            return "permanent"
        match = _DURATION.match(text)
        if not text or not match:
            raise ValueError(
                f"Ban duration must look like 30m, 12h, 7d or 1d12h (or 'permanent'), got {duration!r}"
            )
        days, hours, mins = (int(g) if g else 0 for g in match.groups())
        minutes = days * 1440 + hours * 60 + mins
        if 1 <= minutes <= _MAX_BAN_MINUTES:
            return text
    if not 1 <= minutes <= _MAX_BAN_MINUTES:
        raise ValueError("Ban duration must be from 1 minute to 10 years")
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    return "".join(f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (mins, "m")) if n)


class CommandHelpers:
    """Mixed into the clients. Each method sends one command with :meth:`run_command`."""

    def run_command(self, command: str, *, check: bool = False) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _send(self, *parts: Any, check: bool) -> Any:
        return self.run_command(" ".join(str(p) for p in parts if p != ""), check=check)

    # Moderation ---------------------------------------------------------------

    def kick(self, player: Target, reason: Optional[str] = None, *, check: bool = True) -> Any:
        """Move someone out of your server, showing the reason. Staff can't be kicked."""
        return self._send("kick", _target(player), _text(reason, "reason") if reason else "", check=check)

    def ban(
        self,
        user: Target,
        reason: Optional[str] = None,
        duration: Union[str, int, timedelta, None] = None,
        *,
        check: bool = True,
    ) -> Any:
        """Ban someone, in the server or not. ``duration`` is ``"30m"``, ``"12h"``, ``"7d"``,
        ``"1d12h"``, a ``timedelta`` or seconds; leave it out for a permanent ban.
        Reasons can be up to 200 characters."""
        parts = ["ban", _target(user, "user")]
        if reason:
            parts.append(_text(reason, "reason", 200))
        if reason or duration is not None:
            # Always end with the duration, so a reason ending in a number isn't read as one.
            parts.append(format_duration(duration))
        return self._send(*parts, check=check)

    def unban(self, user: Target, *, check: bool = True) -> Any:
        """Lift someone's ban."""
        return self._send("unban", _target(user, "user"), check=check)

    def jail(self, player: Target, seconds: Optional[int] = None, *, check: bool = True) -> Any:
        """Jail someone as an arrest would, for 10 to 3,600 seconds (or the usual sentence)."""
        return self._send("jail", _target(player),
                          _int_range(seconds, 10, 3600, "seconds") if seconds is not None else "",
                          check=check)

    def release(self, player: Target, *, check: bool = True) -> Any:
        """Release someone from jail."""
        return self._send("release", _target(player), check=check)

    def wanted(self, players: Target, level: int, *, check: bool = True) -> Any:
        """Set a wanted level from 0 to 3. ``players`` can be a name, ``all``, ``team:Civilian``…"""
        return self._send("wanted", _target(players, "players"), _int_range(level, 0, 3, "level"), check=check)

    def pm(self, players: Target, message: str, *, check: bool = True) -> Any:
        """Send a private message, shown with your server's name and logo."""
        return self._send("pm", _target(players, "players"), _text(message, "message"), check=check)

    def resolve_modcall(self, case_id: Target, *, check: bool = True) -> Any:
        """Mark a mod call (help request) as handled. The ``CaseId`` is in ``ModCalls``."""
        return self._send("modcall", "resolve", _target(case_id, "case_id"), check=check)

    # Staff and groups ---------------------------------------------------------

    def rank(self, user: Target, rank: str, *, check: bool = True) -> Any:
        """Put someone on the staff with a rank (its name or Id, e.g. ``"Admin"``), or change it."""
        return self._send("rank", _target(user, "user"), _text(rank, "rank"), check=check)

    def unrank(self, user: Target, *, check: bool = True) -> Any:
        """Take someone off the staff, whatever their rank."""
        return self._send("unrank", _target(user, "user"), check=check)

    def group_add(self, user: Target, group: str, *, check: bool = True) -> Any:
        """Add someone to one of your groups (AdvancedServer)."""
        return self._send("group", "add", _target(user, "user"), _text(group, "group"), check=check)

    def group_remove(self, user: Target, group: str, *, check: bool = True) -> Any:
        """Take someone out of one of your groups (AdvancedServer)."""
        return self._send("group", "remove", _target(user, "user"), _text(group, "group"), check=check)

    def make_admin(self, user: Target, *, check: bool = True) -> Any:
        """Give someone the built-in Admin rank (the ``admin`` command)."""
        return self._send("admin", _target(user, "user"), check=check)

    def make_manager(self, user: Target, *, check: bool = True) -> Any:
        """Give someone the built-in Manager rank (the ``manager`` command)."""
        return self._send("manager", _target(user, "user"), check=check)

    def remove_admin(self, user: Target, *, check: bool = True) -> Any:
        """Take someone off the staff (the ``unadmin`` command). It won't remove a Manager."""
        return self._send("unadmin", _target(user, "user"), check=check)

    def remove_manager(self, user: Target, *, check: bool = True) -> Any:
        """Take a Manager off the staff (the ``unmanager`` command). It only works on a Manager."""
        return self._send("unmanager", _target(user, "user"), check=check)

    def list_ranks(self, *, check: bool = True) -> Any:
        """The ranks, highest first, and how many hold each, in ``Message``. ``get_staff()`` has
        them as data."""
        return self._send("ranks", check=check)

    def create_rank(self, rank: Mapping[str, Any], *, check: bool = True) -> Any:
        """Add a rank at the bottom (AdvancedServer)::

            api.create_rank({"Name": "CID", "Colour": "#2266FF", "Permissions": ["command.kick"]})

        Only ``Name`` is needed (up to 24 characters). ``Permissions`` are the keys
        ``Staff["Ranks"]`` gives; ``Sync`` (``{"GroupId": …, "Rank": …}``) is the Roblox group that
        gives it. Up to 50 ranks. A new name is text players read: one a minute."""
        if not isinstance(rank, Mapping) or not str(rank.get("Name") or "").strip():
            raise ValueError(f"rank must be a dict with a Name, got {rank!r}")
        return self._send("ranks", "create", _object(rank, "rank"), check=check)

    def edit_rank(self, rank: str, changes: Mapping[str, Any], *, check: bool = True) -> Any:
        """Change a rank, by name or Id (AdvancedServer). What you leave out stays; ``Permissions``
        replaces the whole list; ``"Colour": False`` or ``"Sync": False`` clears it. The built-in
        ranks can be edited too."""
        return self._send("ranks", "edit", _text(rank, "rank"), _object(changes, "changes"), check=check)

    def delete_rank(self, rank: str, *, check: bool = True) -> Any:
        """Delete a rank, by name or Id (AdvancedServer). Whoever held it comes off the staff."""
        return self._send("ranks", "delete", _text(rank, "rank"), check=check)

    def order_ranks(self, ranks: Sequence[str], *, check: bool = True) -> Any:
        """Put every rank in order, highest first, by name or Id (AdvancedServer). A higher rank
        manages the ones below it."""
        return self._send("ranks", "order", _names(ranks, "ranks"), check=check)

    def list_groups(self, *, check: bool = True) -> Any:
        """Your groups and how many are in each, in ``Message`` (AdvancedServer). ``get_groups()``
        has them as data."""
        return self._send("groups", check=check)

    def create_group(self, group: Mapping[str, Any], *, check: bool = True) -> Any:
        """Add a group (AdvancedServer): ``{"Name": "Undercover Police", "Sync": {"GroupId": …,
        "Rank": 10}}``. Only ``Name`` is needed (up to 30 characters). Up to 50 groups. Add people
        with :meth:`group_add`."""
        if not isinstance(group, Mapping) or not str(group.get("Name") or "").strip():
            raise ValueError(f"group must be a dict with a Name, got {group!r}")
        return self._send("groups", "create", _object(group, "group"), check=check)

    def edit_group(self, group: str, changes: Mapping[str, Any], *, check: bool = True) -> Any:
        """Change a group, by name or Id (AdvancedServer). ``"Sync": False`` clears its sync."""
        return self._send("groups", "edit", _text(group, "group"), _object(changes, "changes"), check=check)

    def delete_group(self, group: str, *, check: bool = True) -> Any:
        """Delete a group, by name or Id (AdvancedServer)."""
        return self._send("groups", "delete", _text(group, "group"), check=check)

    def order_groups(self, groups: Sequence[str], *, check: bool = True) -> Any:
        """Put every group in order, by name or Id (AdvancedServer)."""
        return self._send("groups", "order", _names(groups, "groups"), check=check)

    # Players and vehicles -----------------------------------------------------

    def set_team(self, player: Target, team: str, *, check: bool = True) -> Any:
        """Put someone on a team, ignoring team limits and locks."""
        return self._send("team", _target(player), _choice(team, TEAMS, "team"), check=check)

    def respawn(self, players: Target, *, check: bool = True) -> Any:
        """Respawn them (the ``load`` command)."""
        return self._send("load", _target(players, "players"), check=check)

    def revive(self, players: Target, *, check: bool = True) -> Any:
        """Get anyone downed back up."""
        return self._send("revive", _target(players, "players"), check=check)

    def teleport(self, players: Target, to_player: Target, *, check: bool = True) -> Any:
        """Teleport them next to another player (the ``tp`` command)."""
        return self._send("tp", _target(players, "players"), _target(to_player, "to_player"), check=check)

    def teleport_to_vehicle(self, players: Target, owner: Target, *, check: bool = True) -> Any:
        """Teleport them next to another player's vehicle (the ``tocar`` command)."""
        return self._send("tocar", _target(players, "players"), _target(owner, "owner"), check=check)

    def set_invincible(self, players: Target, invincible: bool = True, *, check: bool = True) -> Any:
        """Make them unable to be hurt by weapons (or able to again), until they leave."""
        return self._send("invincible" if invincible else "uninvincible", _target(players, "players"), check=check)

    def give(self, players: Target, tool: str, *, check: bool = True) -> Any:
        """Give a RoleplayKit tool: megaphone, firestarter, lectern, flag or staffcuffs."""
        return self._send("give", _target(players, "players"), _choice(tool, TOOLS, "tool"), check=check)

    def despawn_vehicle(self, player: Target, *, check: bool = True) -> Any:
        """Put someone's vehicle away (the ``despawn`` command)."""
        return self._send("despawn", _target(player), check=check)

    def remove_vehicle(self, plate_or_player: Target, *, check: bool = True) -> Any:
        """Remove a vehicle by registration (``"RJ75 FLK"``) or by its owner."""
        target = str(plate_or_player).replace(" ", "")
        return self._send("removevehicle", _target(target, "plate_or_player"), check=check)

    def spawn_vehicle(self, player: Target, custom_vehicle_id: str, *, check: bool = True) -> Any:
        """Spawn one of your FleetKit custom vehicles in front of them."""
        return self._send("spawnvehicle", _target(player), _target(custom_vehicle_id, "custom_vehicle_id"),
                          check=check)

    def repair(self, player: Target, *, check: bool = True) -> Any:
        """Fully repair someone's vehicle, tyres included."""
        return self._send("repair", _target(player), check=check)

    def refuel(self, player: Target, *, check: bool = True) -> Any:
        """Fill someone's tank or battery."""
        return self._send("refuel", _target(player), check=check)

    # World and messages -------------------------------------------------------

    def set_time(self, hour: float, *, check: bool = True) -> Any:
        """Set the clock to an hour from 0 to 24 (``13.5`` is 13:30)."""
        try:
            value = float(hour)
        except (TypeError, ValueError):
            raise ValueError(f"hour must be a number, got {hour!r}") from None
        if not 0 <= value <= 24:
            raise ValueError(f"hour must be from 0 to 24, got {hour}")
        return self._send("time", f"{value:g}", check=check)

    def lock_time(self, locked: bool = True, *, check: bool = True) -> Any:
        """Stop the clock (or start it again with ``locked=False``)."""
        return self._send("locktime" if locked else "unlocktime", check=check)

    def set_weather(self, weather: str, *, check: bool = True) -> Any:
        """Clear, Rain, Snow or Thunderstorm."""
        return self._send("weather", _choice(weather, WEATHER, "weather").lower(), check=check)

    def lock_weather(self, locked: bool = True, *, check: bool = True) -> Any:
        """Stop the weather changing by itself (or let it again with ``locked=False``)."""
        return self._send("lockweather" if locked else "unlockweather", check=check)

    def announce(self, message: str, *, check: bool = True) -> Any:
        """An announcement to everyone."""
        return self._send("announce", _text(message, "message"), check=check)

    def team_announce(self, team: str, message: str, *, check: bool = True) -> Any:
        """An announcement to one team."""
        return self._send("teamannounce", _choice(team, ANNOUNCE_TEAMS, "team"), _text(message, "message"), check=check)

    def alert(self, message: str, style: str = "normal", *, check: bool = True) -> Any:
        """An alert to everyone, ``style`` ``"normal"``, ``"yellow"`` or ``"red"``."""
        command = ALERT_STYLES[_choice(style, ALERT_STYLES, "style")]
        return self._send(command, _text(message, "message"), check=check)

    def set_message(self, message: str, *, check: bool = True) -> Any:
        """Pin a message on everyone's screen until it's removed."""
        return self._send("setmessage", _text(message, "message"), check=check)

    def remove_message(self, *, check: bool = True) -> Any:
        """Remove the pinned message."""
        return self._send("removemessage", check=check)

    def countdown(self, seconds: int, *, check: bool = True) -> Any:
        """Show everyone a countdown. ``0`` stops it."""
        return self._send("countdown", _int_range(seconds, 0, 10 ** 7, "seconds"), check=check)

    def speed_limit(self, mph: Optional[int], *, check: bool = True) -> Any:
        """Limit every vehicle to 5-200 MPH (RoleplayKit). ``None`` or ``0`` lifts it."""
        value = "off" if not mph else _int_range(mph, 5, 200, "mph")
        return self._send("speedlimit", value, check=check)

    # Control room and callouts ------------------------------------------------

    def create_incident(self, team: str, priority: int, x: float, z: float, text: str, *,
                        check: bool = True) -> Any:
        """Open a control-room incident at ``x, z`` (studs) for an emergency team, priority 1-3.
        The new incident's ID is in the result's ``Message``."""
        return self._send(
            "incident", "create", _choice(team, EMERGENCY_TEAMS, "team"),
            _int_range(priority, 1, 3, "priority"), _number(x, "x"), _number(z, "z"),
            _text(text, "text", 200), check=check,
        )

    def assign_incident(self, incident_id: str, player: Target, *, check: bool = True) -> Any:
        """Send a unit to an incident."""
        return self._send("incident", "assign", _target(incident_id, "incident_id"), _target(player), check=check)

    def close_incident(self, incident_id: str, *, check: bool = True) -> Any:
        """Close an incident."""
        return self._send("incident", "close", _target(incident_id, "incident_id"), check=check)

    def radio(self, team: str, message: str, *, check: bool = True) -> Any:
        """A radio message from Control to an emergency team."""
        return self._send("radio", _choice(team, EMERGENCY_TEAMS, "team"), _text(message, "message"), check=check)

    def start_callout(self, team: str, key: str, *, check: bool = True) -> Any:
        """Start a callout for an emergency team by its key (RoleplayKit; ``list_callouts`` shows
        keys, and they're case-sensitive)."""
        return self._send("callout", _choice(team, EMERGENCY_TEAMS, "team"), _target(key, "key"), check=check)

    def ambulance_callout(self, player: Optional[Target] = None, *, check: bool = True) -> Any:
        """A patient callout for that paramedic, or the first one free (RoleplayKit)."""
        return self._send("callout", "ambulance", _target(player) if player is not None else "", check=check)

    def list_callouts(self, *, check: bool = True) -> Any:
        """The callouts you can start, with their keys, in the result's ``Message``."""
        return self._send("callouts", check=check)

    def stop_fires(self, *, check: bool = True) -> Any:
        """Put out every fire and end every fire callout (RoleplayKit)."""
        return self._send("stopfires", check=check)

    # MapKit -------------------------------------------------------------------
    #
    # A ``slot`` is one of the server's saves: its number in the list (``3``), its ``Id`` or its
    # name, all in ``get_map()["Slots"]``.

    def load_map(self, slot: Target, *, check: bool = True) -> Any:
        """Put a save on the map, in place of what's there (MapKit). ``slot`` is the save's number,
        ``Id`` or name."""
        return self._send("map", "load", _slot(slot), check=check)

    def save_map(self, slot: Optional[Target] = None, *, check: bool = True) -> Any:
        """Save the map into the save that's on it, or over another one (MapKit)."""
        return self._send("map", "save", _slot(slot) if slot is not None else "", check=check)

    def save_map_as(self, name: str, *, check: bool = True) -> Any:
        """Save the map as a new save (MapKit, up to 50). Needs someone in the server, and names
        can only be sent once a minute."""
        return self._send("map", "saveas", _text(name, "name"), check=check)

    def rename_map(self, slot: Target, name: str, *, check: bool = True) -> Any:
        """Rename a save (MapKit). Needs someone in the server, and names can only be sent once a
        minute."""
        return self._send("map", "rename", _slot(slot), _text(name, "name"), check=check)

    def delete_map(self, slot: Target, *, check: bool = True) -> Any:
        """Delete a save for good (MapKit)."""
        return self._send("map", "delete", _slot(slot), check=check)

    def set_startup_map(self, slot: Optional[Target], *, check: bool = True) -> Any:
        """Make a save the only one that loads when the server starts, or ``None`` for none
        (MapKit)."""
        return self._send("map", "startup", _slot(slot) if slot is not None else "off", check=check)

    def add_startup_map(self, slot: Target, *, check: bool = True) -> Any:
        """Load one more save when the server starts (MapKit). They load in the order they were
        added: the first is the one built onto, the rest are added to the map with it. The list
        is ``get_map()["Startups"]``."""
        return self._send("map", "startup", "add", _slot(slot), check=check)

    def remove_startup_map(self, slot: Target, *, check: bool = True) -> Any:
        """Stop a save loading when the server starts (MapKit)."""
        return self._send("map", "startup", "remove", _slot(slot), check=check)

    def merge_maps(self, first: Target, second: Target, name: Optional[str] = None, *,
                   check: bool = True) -> Any:
        """Make a new save from two of this server's saves (MapKit), called ``name`` or
        ``"<first> + <second>"``. Items stay where they were built and exact duplicates in the
        second are dropped. Neither save changes. It uses the saved versions, not unsaved changes."""
        return self._send("map", "merge", _slot(first), _slot(second), _text(name, "name") if name else "",
                          check=check)

    def discard_map_changes(self, *, check: bool = True) -> Any:
        """Take the map back to how its save was last saved (MapKit)."""
        return self._send("map", "discard", check=check)

    def clear_map(self, *, check: bool = True) -> Any:
        """Take everything off the map (MapKit). The saves are kept."""
        return self._send("map", "clear", check=check)

    def share_map(self, slot: Target, *, check: bool = True) -> Any:
        """Make a code for a copy of a save, which another server can import (MapKit). The code is
        in ``Message``. It also carries any of your custom signs and vehicles in the save."""
        return self._send("map", "share", _slot(slot), check=check)

    def get_map_share_code(self, slot: Target, *, check: bool = True) -> Any:
        """A save's current share code, in ``Message``, without making a new one (MapKit)."""
        return self._send("map", "sharecode", _slot(slot), check=check)

    def import_map(self, code: str, name: Optional[str] = None, *, custom: bool = False,
                   check: bool = True) -> Any:
        """Make a new save from a share code (MapKit), under ``name`` if you give one.
        ``custom=True`` also adds the custom signs and vehicles that come with it to your own."""
        return self._send("map", "import", _target(code, "code"), "--custom" if custom else "",
                          _text(name, "name") if name else "", check=check)

    def place_map_items(self, items: Iterable[Mapping[str, Any]], *, check: bool = True) -> Any:
        """Put up to 500 items on the map at once (MapKit)::

            api.place_map_items([{"Id": "sign:RoadClosed", "X": -616.3, "Y": 4, "Z": 1712.9, "Yaw": 90}])

        Each needs an ``Id`` (from the Catalogue's ``MapKit`` list), ``X``, ``Y`` and ``Z``, and can
        have ``Yaw``, ``Tilt``, ``Roll``, ``Scale``, ``Value`` and ``Props``. The new items' ``Uid``s
        are in ``Message``."""
        return self._send("map", "place", _map_items(items, "Id", "X", "Y", "Z"), check=check)

    def move_map_items(self, items: Iterable[Mapping[str, Any]], *, check: bool = True) -> Any:
        """Move up to 500 items that are already on the map (MapKit). Like
        :meth:`place_map_items`, but with each item's ``Uid`` in place of ``Id``."""
        return self._send("map", "move", _map_items(items, "Uid", "X", "Y", "Z"), check=check)

    def remove_map_items(self, uids: Union[str, Sequence[str]], *, check: bool = True) -> Any:
        """Take one item or up to 500 off the map, by ``Uid`` (MapKit)."""
        chosen: List[str] = [uids] if isinstance(uids, str) else list(uids)
        if not 1 <= len(chosen) <= MAX_MAP_ITEMS:
            raise ValueError(f"uids must have from 1 to {MAX_MAP_ITEMS} items in it, got {len(chosen)}")
        return self._send("map", "remove", *(_target(uid, "uid") for uid in chosen), check=check)

    def set_map_item(self, uid: str, value: Union[str, int], *, check: bool = True) -> Any:
        """Change an item's setting (MapKit), such as a speed camera's limit in mph."""
        return self._send("map", "set", _target(uid, "uid"), _text(value, "value"), check=check)

    def resize_map_item(self, uid: str, x: float, y: Optional[float] = None, z: Optional[float] = None,
                        *, check: bool = True) -> Any:
        """Resize an item (MapKit), in times its normal size: one number for all of it, or ``x``,
        ``y`` and ``z``. ``1`` puts it back. Only Blocks, Custom and Plants items can be resized."""
        if (y is None) != (z is None):
            raise ValueError("Give one size for the whole item, or all of x, y and z")
        sizes = [_number(size, "size") for size in (x, y, z) if size is not None]
        if not all(float(size) >= 0.1 for size in sizes):
            raise ValueError(f"Sizes must be 0.1 or more, got {', '.join(sizes)}")
        return self._send("map", "size", _target(uid, "uid"), *sizes, check=check)

    def style_map_item(self, uid: str, style: Mapping[str, Any], *, check: bool = True) -> Any:
        """Set an item's whole style (MapKit), e.g. ``{"C": "C4281C", "M": "Neon", "T": 0.3}``: ``C``
        colour, ``M`` material, ``T`` transparency, ``N`` whether it collides, ``I`` a picture.
        Anything left out goes back to the item's own; ``{}`` takes the style off."""
        if not isinstance(style, Mapping):
            raise ValueError(f"style must be a dict, got {style!r}")
        return self._send("map", "style", _target(uid, "uid"), _json(dict(style), "style"), check=check)

    # Server -------------------------------------------------------------------

    def set_setting(self, name: str, value: Any, *, check: bool = True) -> Any:
        """Change a Server Management setting. ``value`` is sent as JSON, so pass Python values:
        ``api.set_setting("TeamLimits", {"Police": 8})``. Lists and objects replace the whole value."""
        return self._send("setting", _target(name, "name"), json.dumps(value, ensure_ascii=False), check=check)

    def set_settings(self, settings: Union[Mapping[str, Any], Sequence[Mapping[str, Any]]], *,
                     check: bool = True) -> Any:
        """Change up to 40 settings at once, as Server Management's Save:
        ``api.set_settings({"Name": "Thames Valley RP", "MaxPlayers": 36})``, or a list of
        ``{"Setting": …, "Value": …, "Rich": …}``. However many have text, it's one use of the
        one-a-minute limit on text players read. Each is checked on its own: ``Message`` says
        which were saved and which weren't."""
        if isinstance(settings, Mapping):
            count = len(settings)
            body = _object(settings, "settings")
        elif isinstance(settings, Sequence) and not isinstance(settings, (str, bytes)):
            if not all(isinstance(entry, Mapping) and entry.get("Setting") for entry in settings):
                raise ValueError("Every entry in the list needs a Setting")
            count = len(settings)
            body = _json([dict(entry) for entry in settings], "settings")
        else:
            raise ValueError(f"settings must be a dict or a list of dicts, got {settings!r}")
        if not 1 <= count <= MAX_SETTINGS:
            raise ValueError(f"settings must have from 1 to {MAX_SETTINGS} in it, got {count}")
        return self._send("settings", body, check=check)

    def merge_setting(self, name: str, changes: Mapping[str, Any], *, check: bool = True) -> Any:
        """Change only some keys of a setting that's an object, leaving the rest:
        ``api.merge_setting("TeamLimits", {"Police": 10, "Fire": "default"})``. ``"default"``
        takes a key back to the game's own. Objects inside merge too."""
        return self._send("merge", _target(name, "name"), _object(changes, "changes"), check=check)

    def restrict_item(self, kind: str, team: str, name: str, requirement: Optional[Mapping[str, Any]] = None,
                      *, check: bool = True) -> Any:
        """Limit who on a team can have one of the game's own items. ``kind`` is vehicle, weapon
        (equipment too), uniform, sign, loadable or trailer; ``name`` is the Catalogue's. With no
        ``requirement`` it's staff only, or e.g. ``{"StaffOnly": True, "Groups": […], "XP": 500}``."""
        return self._send("restrict", _choice(kind, RESTRICT_KINDS, "kind"), _choice(team, TEAMS, "team"),
                          _text(name, "name"),
                          _object(requirement, "requirement") if requirement is not None else "", check=check)

    def unrestrict_item(self, kind: str, team: str, name: str, *, check: bool = True) -> Any:
        """Let everyone on the team have one of the game's own items again."""
        return self._send("unrestrict", _choice(kind, RESTRICT_KINDS, "kind"), _choice(team, TEAMS, "team"),
                          _text(name, "name"), check=check)

    # Your own lists: custom vehicles (FleetKit), signs, uniforms and radio channels
    # (RoleplayKit), welcome cards (AdvancedServer), tags and thumbnails, an item at a time.
    # ``which`` is an item's name (a card's title), its Id, or a whole number for its place (1 is
    # the first).

    def list_custom(self, kind: str, *, check: bool = True) -> Any:
        """One of your lists, in ``Message``: vehicles, signs, cards, uniforms, channels, tags or
        thumbnails."""
        return self._send(_choice(kind, CUSTOM_LISTS, "kind"), check=check)

    def add_custom(self, kind: str, item: Any, team: Optional[str] = None, *, check: bool = True) -> Any:
        """Add an item at the end of a list: a dict of the setting's fields
        (``api.add_custom("vehicles", {"Name": "Dog Van", "Base": "Fard Transport", …})``), or for
        tags and thumbnails the tag or image ID. Uniforms are per team, so they need ``team``."""
        chosen = _choice(kind, CUSTOM_LISTS, "kind")
        if (chosen == "uniforms") != (team is not None):
            raise ValueError("team is needed for uniforms, and only for them")
        value = _text(item, "item") if chosen in PLAIN_LISTS else _object(item, "item")
        return self._send(chosen, "add", _choice(team, TEAMS, "team") if team is not None else "", value,
                          check=check)

    def edit_custom(self, kind: str, which: Target, changes: Mapping[str, Any], *, check: bool = True) -> Any:
        """Change an item in a list: only the fields you send change. Not for tags or thumbnails."""
        chosen = _choice(kind, CUSTOM_LISTS, "kind")
        if chosen in PLAIN_LISTS:
            raise ValueError(f"{chosen} can't be edited: delete it and add it again")
        return self._send(chosen, "edit", _which(which), _object(changes, "changes"), check=check)

    def delete_custom(self, kind: str, which: Target, *, check: bool = True) -> Any:
        """Take an item out of a list."""
        return self._send(_choice(kind, CUSTOM_LISTS, "kind"), "delete", _which(which), check=check)

    def move_custom(self, kind: str, which: Target, position: int, *, check: bool = True) -> Any:
        """Move an item to another place in its list (1 is the first). Uniforms move within their
        team."""
        return self._send(_choice(kind, CUSTOM_LISTS, "kind"), "move", _which(which),
                          _int_range(position, 1, 10 ** 6, "position"), check=check)

    def set_default_channel(self, team: str, channel: str, *, check: bool = True) -> Any:
        """The radio channel a team's radio starts on (RoleplayKit); ``"game"`` for the game's own."""
        return self._send("channels", "default", _choice(team, TEAMS, "team"), _text(channel, "channel"),
                          check=check)

    def route_channel(self, key: str, channel: str, *, check: bool = True) -> Any:
        """Where an alarm or callout goes on the radio, e.g. ``api.route_channel("Robbery",
        "Firearms")`` (RoleplayKit); ``"default"`` for the team's default. The keys are the
        RadioChannels setting's ``Routes``."""
        return self._send("channels", "route", _target(key, "key"), _text(channel, "channel"), check=check)

    def share_custom(self, kind: str, name: str, *, check: bool = True) -> Any:
        """Make a share code for one of your custom vehicles, uniforms or signs (by name or Id), as
        its page's Share button. The code is in ``Message``."""
        return self._send("share", _choice(kind, SHARE_KINDS, "kind"), _text(name, "name"), check=check)

    def get_custom_share_code(self, kind: str, name: str, *, check: bool = True) -> Any:
        """A custom vehicle's, uniform's or sign's current share code, in ``Message``, without
        making one. A design changed since it was shared has none."""
        return self._send("sharecode", _choice(kind, SHARE_KINDS, "kind"), _text(name, "name"), check=check)

    def import_custom(self, code: str, *, check: bool = True) -> Any:
        """Add a shared vehicle, uniform or sign to yours from its code, as its page's Import. A
        map code (``M-…``) makes a new map save, as :meth:`import_map` does."""
        return self._send("import", _target(code, "code"), check=check)

    def new_join_code(self, *, check: bool = True) -> Any:
        """Replace the join code with a new random one. The new code is in ``Message``."""
        return self._send("joincode", check=check)

    def queue_remove(self, user: Target, *, check: bool = True) -> Any:
        """Take someone out of the join queue."""
        return self._send("queue", "remove", _target(user, "user"), check=check)

    def queue_front(self, user: Target, *, check: bool = True) -> Any:
        """Move someone to the front of the join queue."""
        return self._send("queue", "front", _target(user, "user"), check=check)

    def clear_placeables(self, player: Target = "all", *, check: bool = True) -> Any:
        """Pick up one person's cones, signs and other placed items, or everyone's."""
        return self._send("clearplaceables", _target(player), check=check)

    def shutdown(self, *, check: bool = True) -> Any:
        """Shut the server down, sending everyone to a public server."""
        return self._send("shutdown", check=check)
