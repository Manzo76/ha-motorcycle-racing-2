# Motorcycle Racing for Home Assistant - Made by Manzo.
# Copyright (c) 2026 Manzo76. All rights reserved. See LICENSE.
"""Provider for the Grand Prix classes: MotoGP, Moto2, Moto3 and MotoE.

Reads the public JSON API that motogp.com itself uses. No key is needed, but it
is an undocumented endpoint, so every field is read defensively and a missing
piece degrades that one sensor rather than the whole integration.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import (
    ProviderError,
    RacingProvider,
    apply_known_cancellations,
    classify_session,
    looks_cancelled,
    fetch_wikipedia_thumbnail,
    circuit_local_to_utc,
    parse_dt,
    to_float,
    to_int,
)
from .models import ChampionRow, RaceEvent, ResultRow, SeriesData, Session, StandingRow

_LOGGER = logging.getLogger(__name__)

BASE = "https://api.motogp.pulselive.com/motogp/v1"

SESSION_LABELS = {
    "FP": "Free Practice",
    "P": "Practice",
    "PR": "Practice",
    "Q": "Qualifying",
    "SPR": "Sprint",
    "RAC": "Race",
    "WUP": "Warm Up",
    "RAC1": "Race 1",
    "RAC2": "Race 2",
}


def _session_name(raw: dict[str, Any]) -> str:
    kind = (raw.get("type") or raw.get("session_type") or "").upper().strip()
    number = raw.get("number")
    label = SESSION_LABELS.get(kind)
    if label is None:
        label = kind.title() if kind else "Session"
    if number and kind in ("FP", "P", "PR", "Q"):
        return f"{label} {number}"
    return label


class MotoGPProvider(RacingProvider):
    """Grand Prix racing data from the official results API."""

    attribution = "Data from motogp.com. Not affiliated with Dorna Sports."

    def __init__(self, session, category_match: str, series_key: str, series_name: str) -> None:
        super().__init__(session)
        self._category_match = category_match
        self._series_key = series_key
        self._series_name = series_name
        self._season_uuid: str | None = None
        self._season_year: str | None = None
        self._category_uuid: str | None = None
        self._fallback = False
        self._circuit_image_cache: dict[str, str | None] = {}

    # -- discovery ---------------------------------------------------------

    async def _async_resolve_season(self) -> None:
        seasons = await self._get_json(f"{BASE}/results/seasons")
        if not isinstance(seasons, list) or not seasons:
            raise ProviderError("No seasons returned by the MotoGP API")
        current = next(
            (s for s in seasons if str(s.get("current")) in ("1", "True", "true")),
            None,
        ) or max(seasons, key=lambda s: to_int(s.get("year")) or 0)
        self._season_uuid = current.get("id")
        self._season_year = str(current.get("year"))

    def _match_category(self, cats: list[Any]) -> str | None:
        wanted = self._category_match.lower()
        for cat in cats:
            name = (cat.get("name") or "").lower().replace("™", "").strip()
            if name.replace(" ", "") == wanted or wanted in name:
                return cat.get("id")
        return None

    async def _async_season_has_events(self, season_uuid: str | None) -> bool:
        """True when the season already lists at least one non-test round.

        The feed creates the new season (and the premier class) well before the
        calendar is published, which leaves every sensor empty in the off-season.
        """
        for finished in ("true", "false"):
            raw = await self._get_json(
                f"{BASE}/results/events",
                {"seasonUuid": season_uuid, "isFinished": finished},
            )
            if isinstance(raw, list) and any(
                isinstance(e, dict) and e.get("id") and not e.get("test") for e in raw
            ):
                return True
        return False

    async def _async_resolve_category(self) -> None:
        cats = await self._get_json(
            f"{BASE}/results/categories", {"seasonUuid": self._season_uuid}
        )
        if not isinstance(cats, list):
            raise ProviderError("No categories returned by the MotoGP API")
        found = self._match_category(cats)
        if found and await self._async_season_has_events(self._season_uuid):
            self._category_uuid = found
            self._fallback = False
            return
        # The feed rolls to the new season before every class is published
        # (off-season Moto2/Moto3). Fall back to the newest earlier season that
        # has this class so the series shows "season complete" instead of
        # failing setup; it is re-checked every poll until the new class appears.
        seasons = await self._get_json(f"{BASE}/results/seasons")
        current_uuid = self._season_uuid
        older = sorted(
            (
                s
                for s in (seasons if isinstance(seasons, list) else [])
                if s.get("id") and s.get("id") != current_uuid
            ),
            key=lambda s: to_int(s.get("year")) or 0,
            reverse=True,
        )
        for season in older[:3]:
            older_cats = await self._get_json(
                f"{BASE}/results/categories", {"seasonUuid": season.get("id")}
            )
            if not isinstance(older_cats, list):
                continue
            found = self._match_category(older_cats)
            if found and await self._async_season_has_events(season.get("id")):
                _LOGGER.info(
                    "%s not published for season %s yet, showing season %s",
                    self._series_name,
                    self._season_year,
                    season.get("year"),
                )
                self._season_uuid = season.get("id")
                self._season_year = str(season.get("year"))
                self._category_uuid = found
                self._fallback = True
                return
        raise ProviderError(
            f"Category {self._category_match!r} not found in season {self._season_year}"
        )

    # -- fetching ----------------------------------------------------------

    async def _async_events(self) -> list[RaceEvent]:
        events: list[RaceEvent] = []
        seen: set[str] = set()
        for finished in (True, False):
            raw = await self._get_json(
                f"{BASE}/results/events",
                {"seasonUuid": self._season_uuid, "isFinished": str(finished).lower()},
            )
            if not isinstance(raw, list):
                continue
            for item in raw:
                event = self._parse_event(item, finished)
                if event and event.event_id not in seen:
                    seen.add(event.event_id)
                    events.append(event)
        events.sort(key=lambda e: e.start or datetime.max.replace(tzinfo=timezone.utc))
        for index, event in enumerate(events, start=1):
            if event.round_number is None:
                event.round_number = index
        return events

    def _parse_event(self, item: dict[str, Any], finished: bool) -> RaceEvent | None:
        event_id = item.get("id")
        if not event_id:
            return None
        if item.get("test"):
            return None
        country = item.get("country") or {}
        circuit = item.get("circuit") or {}
        files = item.get("event_files") or {}
        poster = None
        for key in ("poster", "main_poster", "event_poster"):
            candidate = files.get(key)
            if isinstance(candidate, dict):
                poster = candidate.get("url") or candidate.get("file")
            elif isinstance(candidate, str):
                poster = candidate
            if poster:
                break
        end_raw = parse_dt(item.get("date_end") or item.get("date_end_utc"))
        if end_raw and end_raw.hour == end_raw.minute == 0:
            end_raw += timedelta(days=1)  # a bare date means "through the end of that day"
        return RaceEvent(
            event_id=str(event_id),
            name=item.get("sponsored_name") or item.get("name") or "Grand Prix",
            short_name=item.get("short_name") or item.get("name"),
            round_number=to_int(item.get("sequence")),
            circuit=circuit.get("name"),
            country=country.get("name"),
            country_iso=country.get("iso"),
            start=circuit_local_to_utc(parse_dt(item.get("date_start") or item.get("date_start_utc")), country.get("iso")),
            end=circuit_local_to_utc(end_raw, country.get("iso")),
            finished=finished,
            poster=poster,
        )

    async def _async_circuit_image(self, circuit: str | None) -> str | None:
        """Look up a circuit layout picture for `circuit`, caching by name."""
        if not circuit:
            return None
        key = circuit.strip().lower()
        if key not in self._circuit_image_cache:
            image = await fetch_wikipedia_thumbnail(self._session, f"{circuit} circuit")
            if not image:
                image = await fetch_wikipedia_thumbnail(self._session, circuit)
            self._circuit_image_cache[key] = image
        return self._circuit_image_cache[key]

    async def _async_sessions(self, event: RaceEvent) -> list[Session]:
        raw = await self._get_json(
            f"{BASE}/results/sessions",
            {"eventUuid": event.event_id, "categoryUuid": self._category_uuid},
        )
        if not isinstance(raw, list):
            return []
        sessions: list[Session] = []
        for item in raw:
            name = _session_name(item)
            start = circuit_local_to_utc(parse_dt(item.get("date")), event.country_iso)
            condition = item.get("condition") or {}
            cancelled, reason = looks_cancelled(item)
            sessions.append(
                Session(
                    name=name,
                    kind=classify_session(item.get("type") or name),
                    start=start,
                    end=start + timedelta(minutes=45) if start else None,
                    circuit=item.get("circuit") or event.circuit,
                    weather={
                        k: v
                        for k, v in {
                            "track": condition.get("track"),
                            "air": condition.get("air"),
                            "ground": condition.get("ground"),
                            "humidity": condition.get("humidity"),
                            "weather": condition.get("weather"),
                        }.items()
                        if v
                    },
                    session_id=str(item.get("id")) if item.get("id") else None,
                    cancelled=cancelled,
                    cancel_reason=reason,
                )
            )
        apply_known_cancellations(
            self._series_key, self._season_year, sessions, event.country, event.country_iso
        )
        sessions.sort(key=lambda s: s.start or datetime.max.replace(tzinfo=timezone.utc))
        return sessions

    async def _async_classification(self, session: Session) -> list[ResultRow]:
        if not session.session_id:
            return []
        raw = await self._get_json(
            f"{BASE}/results/session/{session.session_id}/classification",
            {"test": "false"},
        )
        rows = (raw or {}).get("classification") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            return []
        results: list[ResultRow] = []
        for item in rows:
            rider = item.get("rider") or {}
            team = item.get("team") or rider.get("team") or {}
            constructor = item.get("constructor") or rider.get("constructor") or {}
            country = rider.get("country") or {}
            gap = item.get("gap") or {}
            results.append(
                ResultRow(
                    position=to_int(item.get("position")),
                    rider=rider.get("full_name")
                    or " ".join(filter(None, [rider.get("name"), rider.get("surname")]))
                    or "Unknown",
                    number=to_int(rider.get("number")),
                    team=team.get("name") if isinstance(team, dict) else team,
                    constructor=constructor.get("name")
                    if isinstance(constructor, dict)
                    else constructor,
                    nationality=country.get("iso") or country.get("name"),
                    time=item.get("time"),
                    gap=gap.get("first") if isinstance(gap, dict) else gap,
                    points=to_float(item.get("points")),
                    status=item.get("status"),
                )
            )
        results.sort(key=lambda r: r.position if r.position is not None else 999)
        return results

    async def _async_standings(
        self, season_uuid: str | None = None, category_uuid: str | None = None
    ) -> tuple[list[StandingRow], list[StandingRow]]:
        raw = await self._get_json(
            f"{BASE}/results/standings",
            {
                "seasonUuid": season_uuid or self._season_uuid,
                "categoryUuid": category_uuid or self._category_uuid,
            },
        )
        rows = (raw or {}).get("classification") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            return [], []
        riders: list[StandingRow] = []
        team_points: dict[str, float] = {}
        for item in rows:
            rider = item.get("rider") or {}
            team = item.get("team") or rider.get("team") or {}
            constructor = item.get("constructor") or {}
            country = rider.get("country") or {}
            team_name = team.get("name") if isinstance(team, dict) else team
            points = to_float(item.get("points")) or 0.0
            riders.append(
                StandingRow(
                    position=to_int(item.get("position")),
                    name=rider.get("full_name")
                    or " ".join(filter(None, [rider.get("name"), rider.get("surname")]))
                    or "Unknown",
                    points=points,
                    team=team_name,
                    constructor=constructor.get("name")
                    if isinstance(constructor, dict)
                    else constructor,
                    nationality=country.get("iso") or country.get("name"),
                    number=to_int(rider.get("number")),
                )
            )
            if team_name:
                team_points[team_name] = team_points.get(team_name, 0.0) + points
        riders.sort(key=lambda r: r.position if r.position is not None else 999)
        teams = [
            StandingRow(position=index, name=name, points=points)
            for index, (name, points) in enumerate(
                sorted(team_points.items(), key=lambda kv: kv[1], reverse=True), start=1
            )
        ]
        return riders, teams

    # -- per-event results (dashboard panel) --------------------------------

    async def async_get_event_results(
        self, event_id: str, only_started: bool = True, country_iso: str | None = None
    ) -> dict[str, Any]:
        """Every session of one weekend with its classification.

        Returns ``{"event": {...}, "sessions": [{...session, "results": [...]}]}``.
        Sessions that have not started yet are listed without results.
        """
        if not self._season_uuid:
            await self._async_resolve_season()
        if not self._category_uuid:
            await self._async_resolve_category()
        event = RaceEvent(event_id=event_id, name="", country_iso=country_iso)
        sessions = await self._async_sessions(event)
        now = datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for session in sessions:
            item = session.as_dict()
            item["id"] = session.session_id
            item["results"] = []
            started = session.start is not None and session.start <= now
            if started or not only_started:
                try:
                    rows = await self._async_classification(session)
                except ProviderError as err:
                    _LOGGER.debug("No classification for %s: %s", session.name, err)
                    rows = []
                item["results"] = [row.as_dict() for row in rows]
            out.append(item)
        return {"event_id": event_id, "sessions": out}

    # -- champion history --------------------------------------------------

    async def async_list_past_seasons(self, limit: int) -> list[tuple[str, str]]:
        """Return up to ``limit`` finished seasons as (year, season uuid), newest first."""
        if not self._season_uuid:
            await self._async_resolve_season()
        seasons = await self._get_json(f"{BASE}/results/seasons")
        if not isinstance(seasons, list):
            return []
        past: list[tuple[int, str]] = []
        for item in seasons:
            year = to_int(item.get("year"))
            uuid = item.get("id")
            if year is None or not uuid or uuid == self._season_uuid:
                continue
            if item.get("current") in (True, 1, "1", "true", "True"):
                continue
            past.append((year, uuid))
        past.sort(reverse=True)
        return [(str(year), uuid) for year, uuid in past[:limit]]

    async def async_get_champion(self, year: str, season_uuid: str) -> ChampionRow | None:
        """Champion of one past season in this class, or None if the class did not run."""
        cats = await self._get_json(
            f"{BASE}/results/categories", {"seasonUuid": season_uuid}
        )
        if not isinstance(cats, list):
            return None
        wanted = self._category_match.lower()
        category_uuid = None
        for cat in cats:
            name = (cat.get("name") or "").lower().replace("™", "").strip()
            if name.replace(" ", "") == wanted or wanted in name:
                category_uuid = cat.get("id")
                break
        if not category_uuid:
            return None
        riders, teams = await self._async_standings(season_uuid, category_uuid)
        if not riders:
            return None
        top = riders[0]
        return ChampionRow(
            season=year,
            rider=top.name,
            team=top.team,
            constructor=top.constructor,
            points=top.points,
            number=top.number,
            team_champion=teams[0].name if teams else None,
        )

    # -- entry point -------------------------------------------------------

    async def async_get_data(self) -> SeriesData:
        if self._fallback:
            # Showing an earlier season: look again in case the new one is out.
            self._season_uuid = None
            self._category_uuid = None
        if not self._season_uuid:
            await self._async_resolve_season()
        if not self._category_uuid:
            await self._async_resolve_category()

        data = SeriesData(
            series_key=self._series_key,
            series_name=self._series_name,
            season=self._season_year,
            attribution=self.attribution,
        )

        events = await self._async_events()
        data.events = events
        now = datetime.now(timezone.utc)

        upcoming = [e for e in events if (e.end or e.start or now) >= now]
        past = [e for e in events if (e.end or e.start or now) < now]
        data.next_event = upcoming[0] if upcoming else None

        if data.next_event:
            data.next_event.circuit_map = await self._async_circuit_image(
                data.next_event.circuit
            )
            data.next_event.sessions = await self._async_sessions(data.next_event)
            remaining = False
            for session in data.next_event.sessions:
                if session.cancelled:
                    continue
                if session.start and session.start >= now:
                    remaining = True
                    if data.next_session is None:
                        data.next_session = session
                        data.next_session_event = data.next_event
                elif (
                    session.start
                    and session.end
                    and session.start <= now <= session.end
                ):
                    data.live_session = session
            # A weekend whose race was cancelled and has nothing left to run is
            # over, even though its calendar window has not closed yet.
            if (
                data.next_event.race_cancelled
                and not remaining
                and data.live_session is None
            ):
                past.append(data.next_event)
                data.next_event = upcoming[1] if len(upcoming) > 1 else None
                data.next_session = None
                data.next_session_event = None
                if data.next_event:
                    data.next_event.circuit_map = await self._async_circuit_image(
                        data.next_event.circuit
                    )
                    data.next_event.sessions = await self._async_sessions(
                        data.next_event
                    )
                    for session in data.next_event.sessions:
                        if not session.cancelled and session.start and session.start >= now:
                            data.next_session = session
                            data.next_session_event = data.next_event
                            break

        # "Last race" is the most recent round that actually produced a race
        # result; a cancelled round is surfaced separately.
        for event in reversed(past):
            if not event.sessions:
                event.sessions = await self._async_sessions(event)
            ran = any(x.kind == "race" and not x.cancelled for x in event.sessions)
            if event.race_cancelled and not ran:
                if data.cancelled_event is None:
                    data.cancelled_event = event
                continue
            data.last_event = event
            break

        if data.last_event:
            if not data.last_event.circuit_map:
                data.last_event.circuit_map = await self._async_circuit_image(
                    data.last_event.circuit
                )
            race = data.last_event.race_session
            if race:
                try:
                    data.last_results = await self._async_classification(race)
                except ProviderError as err:
                    _LOGGER.debug("No classification for %s: %s", race.name, err)

        try:
            data.rider_standings, data.team_standings = await self._async_standings()
        except ProviderError as err:
            _LOGGER.debug("No standings available: %s", err)

        return data
