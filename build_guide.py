#!/usr/bin/env python3
"""Build a compact XMLTV for exact M3U tvg-id matches."""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCES = ROOT / "config" / "sources.txt"
DEFAULT_IDS = ROOT / "config" / "tvg_ids.txt"
DEFAULT_OUTPUT = ROOT / "site" / "guide.xml"
PAST_HOURS = 6
# Keep ~30h ahead so tomorrow's grid is never cut short; feeds that only
# publish ~14-30h ahead simply end earlier, but nothing available is dropped.
FUTURE_HOURS = 30
MAX_DOWNLOAD_WORKERS = 4
BARE_AMPERSAND = re.compile(rb"&(?!(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)")
INVALID_XML_CHARS = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def read_lines(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_xmltv_time(value: str) -> datetime | None:
    """Parse XMLTV YYYYMMDDHHMMSS with optional numeric timezone; return UTC."""
    value = (value or "").strip()
    if len(value) < 14:
        return None
    try:
        base = datetime.strptime(value[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None

    suffix = value[14:].strip()
    if not suffix or suffix.upper() == "Z":
        return base.replace(tzinfo=timezone.utc)
    if len(suffix) != 5 or suffix[0] not in "+-" or not suffix[1:].isdigit():
        return None
    hours, minutes = int(suffix[1:3]), int(suffix[3:5])
    if hours > 23 or minutes > 59:
        return None
    offset = timedelta(hours=hours, minutes=minutes)
    if suffix[0] == "-":
        offset = -offset
    try:
        return base.replace(tzinfo=timezone(offset)).astimezone(timezone.utc)
    except ValueError:
        return None


def download_one(index: int, url: str, destination: Path) -> tuple[int, Path | None, str | None]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "ETV-XMLTV-Aggregator/1.0",
            "Accept": "application/xml, text/xml, application/gzip, */*",
            "Accept-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response, destination.open("wb") as out:
            shutil.copyfileobj(response, out, length=1024 * 1024)
        if destination.stat().st_size == 0:
            return index, None, "empty response"
        return index, destination, None
    except urllib.error.HTTPError as exc:
        destination.unlink(missing_ok=True)
        return index, None, f"HTTP {exc.code}"
    except Exception as exc:  # continue with the other public feeds
        destination.unlink(missing_ok=True)
        return index, None, type(exc).__name__


def sanitize_xmltv(source_path: Path) -> Path:
    """Write a parseable copy of a malformed XMLTV file and return its path.

    Some public feeds ship invalid XML (a bare '&' in a title, stray control
    characters). Escape/strip those so a single bad feed does not lose the
    channels it carries.
    """
    destination = source_path.with_name(source_path.name + ".sanitized")
    data = source_path.read_bytes()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    data = BARE_AMPERSAND.sub(b"&amp;", data)
    data = INVALID_XML_CHARS.sub(b"", data)
    destination.write_bytes(data)
    return destination


def process_source(
    source_path: Path,
    target_ids: set[str],
    window_start: datetime,
    window_end: datetime,
    channel_output: Path,
    programme_output: Path,
    previously_seen_channels: set[str],
) -> dict[str, object]:
    """Stream one XMLTV file, retaining exact-ID channels/programmes only."""
    try:
        return _stream_source(
            source_path,
            target_ids,
            window_start,
            window_end,
            channel_output,
            programme_output,
            previously_seen_channels,
        )
    except ET.ParseError as exc:
        print(f"malformed XMLTV ({exc}); sanitizing and retrying")
        repaired = sanitize_xmltv(source_path)
        try:
            return _stream_source(
                repaired,
                target_ids,
                window_start,
                window_end,
                channel_output,
                programme_output,
                previously_seen_channels,
            )
        finally:
            repaired.unlink(missing_ok=True)


def _stream_source(
    source_path: Path,
    target_ids: set[str],
    window_start: datetime,
    window_end: datetime,
    channel_output: Path,
    programme_output: Path,
    previously_seen_channels: set[str],
) -> dict[str, object]:
    channel_count = 0
    programme_count = 0
    matched_channel_ids: set[str] = set()
    root_seen = False

    with source_path.open("rb") as raw, channel_output.open("w", encoding="utf-8") as channels_out, programme_output.open("w", encoding="utf-8") as programmes_out:
        magic = raw.read(2)
        raw.seek(0)
        stream = gzip.GzipFile(fileobj=raw) if magic == b"\x1f\x8b" else raw
        try:
            iterator = ET.iterparse(stream, events=("start", "end"))
            root = None
            for event, element in iterator:
                if event == "start" and root is None:
                    root = element
                    root_seen = local_name(root.tag) == "tv"
                    if not root_seen:
                        raise ValueError("root element is not <tv>")
                    continue
                if event != "end":
                    continue

                tag = local_name(element.tag)
                if tag == "channel":
                    original_id = element.attrib.get("id", "").strip()
                    normalized_id = original_id.casefold()
                    if normalized_id and normalized_id in target_ids:
                        if normalized_id not in previously_seen_channels and normalized_id not in matched_channel_ids:
                            channels_out.write(ET.tostring(element, encoding="unicode"))
                            channels_out.write("\n")
                            matched_channel_ids.add(normalized_id)
                            channel_count += 1
                    element.clear()
                    if root is not None:
                        root.clear()
                elif tag == "programme":
                    channel_id = element.attrib.get("channel", "").strip().casefold()
                    if channel_id in target_ids:
                        start = parse_xmltv_time(element.attrib.get("start", ""))
                        stop = parse_xmltv_time(element.attrib.get("stop", ""))
                        if start is not None and stop is not None and stop > start and stop >= window_start and start <= window_end:
                            programmes_out.write(ET.tostring(element, encoding="unicode"))
                            programmes_out.write("\n")
                            programme_count += 1
                    element.clear()
                    if root is not None:
                        root.clear()
            if not root_seen:
                raise ValueError("empty or invalid XMLTV document")
        finally:
            if stream is not raw:
                stream.close()

    return {
        "channels": channel_count,
        "programmes": programme_count,
        "matched_channel_ids": matched_channel_ids,
    }


def append_file(source: Path, destination) -> None:
    with source.open("r", encoding="utf-8") as handle:
        shutil.copyfileobj(handle, destination)


def child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if local_name(child.tag) == name.lower():
            return "".join(child.itertext()).strip()
    return ""


def collection_id_from_icon(icon_url: str) -> str:
    marker = "/collection/"
    lower = icon_url.lower()
    at = lower.find(marker)
    if at < 0:
        return ""
    parts = icon_url[at + len(marker):].split("/")
    if len(parts) < 3 or not parts[2].isdigit() or len(parts[2]) < 5:
        return ""
    return parts[2]


def write_json_guide(xml_path: Path, json_path: Path, generated_at: datetime) -> int:
    """Publish compact flat JSON so Roku can decode the guide in one native parse."""
    count = 0
    temporary_path = json_path.with_suffix(json_path.suffix + ".tmp")
    with xml_path.open("rb") as source, temporary_path.open("w", encoding="utf-8", newline="\n") as output:
        output.write('{"generatedAt":')
        json.dump(generated_at.astimezone(timezone.utc).isoformat(), output, ensure_ascii=False)
        output.write(',"programmes":[\n')
        first = True
        iterator = ET.iterparse(source, events=("start", "end"))
        root = None
        for event, element in iterator:
            if event == "start" and root is None:
                root = element
                continue
            if event != "end" or local_name(element.tag) != "programme":
                continue
            start = parse_xmltv_time(element.attrib.get("start", ""))
            stop = parse_xmltv_time(element.attrib.get("stop", ""))
            channel_id = element.attrib.get("channel", "").strip()
            if start is None or stop is None or stop <= start or not channel_id:
                element.clear()
                if root is not None:
                    root.clear()
                continue
            title = child_text(element, "title") or "No information available"
            if len(title) > 180:
                title = title[:180]
            description = child_text(element, "desc")
            subtitle = child_text(element, "sub-title")
            if not description or (len("".join(c for c in description if c.isdigit())) == 8 and subtitle):
                description = subtitle or description
            description = description[:600]
            categories: list[str] = []
            for child in element:
                if local_name(child.tag) == "category":
                    value = "".join(child.itertext()).strip()[:40]
                    if value and value not in categories:
                        categories.append(value)
            rating = "N/A"
            episode = child_text(element, "episode-num") or "Live TV"
            for child in element:
                if local_name(child.tag) == "rating":
                    rating = child_text(child, "value") or "N/A"
                    break
            rating = rating[:24]
            episode = episode[:64]
            icon_url = ""
            for child in element:
                if local_name(child.tag) == "icon":
                    icon_url = child.attrib.get("src", "")
                    break
            collection_id = collection_id_from_icon(icon_url)
            showcase_uri = ""
            if collection_id and "/" in icon_url:
                showcase_uri = icon_url.rsplit("/", 1)[0] + "/showcaseBanner_1920x1080.jpg"
            record = {
                "channel": channel_id,
                "startUtc": int(start.timestamp() // 60),
                "stopUtc": int(stop.timestamp() // 60),
                "title": title,
                "description": description,
                "category": categories[0] if categories else "",
                "categories": categories,
                "rating": rating,
                "episode": episode,
                "tivoCollectionId": collection_id,
                "showcaseUri": showcase_uri,
            }
            if not first:
                output.write(",\n")
            json.dump(record, output, ensure_ascii=False, separators=(",", ":"))
            first = False
            count += 1
            element.clear()
            if root is not None:
                root.clear()
        output.write('\n]}\n')
    temporary_path.replace(json_path)
    return count


def build(
    sources_path: Path,
    ids_path: Path,
    output_path: Path,
    now: datetime | None = None,
    past_hours: int = PAST_HOURS,
    future_hours: int = FUTURE_HOURS,
) -> dict[str, int]:
    source_entries = read_lines(sources_path)
    sources: list[str] = []
    for entry in source_entries:
        if entry.startswith("@env:"):
            variable_name = entry[5:].strip()
            secret_url = os.environ.get(variable_name, "").strip()
            if not secret_url:
                raise ValueError(f"Required Actions secret {variable_name} is not configured")
            sources.append(secret_url)
        else:
            sources.append(entry)
    raw_ids = read_lines(ids_path)
    target_ids = {value.casefold() for value in raw_ids}
    if not sources:
        raise ValueError(f"Add public XMLTV URLs, one per line, to {sources_path}")
    if not target_ids:
        raise ValueError(f"Add exact M3U tvg-id values, one per line, to {ids_path}")

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    window_start = now - timedelta(hours=past_hours)
    window_end = now + timedelta(hours=future_hours)
    print(
        f"guide window: {window_start:%Y-%m-%d %H:%M} UTC -> {window_end:%Y-%m-%d %H:%M} UTC "
        f"(-{past_hours}h / +{future_hours}h)"
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    total_channels = 0
    total_programmes = 0
    valid_sources = 0
    seen_channel_ids: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="etv-xmltv-") as temporary_directory:
        temp_dir = Path(temporary_directory)
        downloaded: list[Path | None] = [None] * len(sources)
        errors: dict[int, str] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_DOWNLOAD_WORKERS) as executor:
            futures = [
                executor.submit(download_one, index, url, temp_dir / f"source-{index + 1}.xmltv")
                for index, url in enumerate(sources)
            ]
            for future in concurrent.futures.as_completed(futures):
                index, path, error = future.result()
                downloaded[index] = path
                if error:
                    errors[index] = error
                    print(f"source {index + 1}/{len(sources)} download failed ({error})")
                else:
                    print(f"source {index + 1}/{len(sources)} downloaded")

        channel_fragments: list[Path] = []
        programme_fragments: list[Path] = []
        for index, source_path in enumerate(downloaded):
            if source_path is None:
                continue
            channels_fragment = temp_dir / f"channels-{index + 1}.fragment"
            programmes_fragment = temp_dir / f"programmes-{index + 1}.fragment"
            try:
                stats = process_source(
                    source_path,
                    target_ids,
                    window_start,
                    window_end,
                    channels_fragment,
                    programmes_fragment,
                    seen_channel_ids,
                )
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                print(f"source {index + 1}/{len(sources)} invalid XMLTV ({detail[:200]}); skipped")
                continue

            valid_sources += 1
            seen_channel_ids.update(stats["matched_channel_ids"])
            channel_fragments.append(channels_fragment)
            programme_fragments.append(programmes_fragment)
            total_channels += int(stats["channels"])
            total_programmes += int(stats["programmes"])
            print(
                f"source {index + 1}/{len(sources)} processed: "
                f"{stats['channels']} exact channels, {stats['programmes']} programmes in window"
            )

        if valid_sources == 0:
            raise RuntimeError("No valid XMLTV source was processed; keeping the previous published guide")

        temporary_output = output_path.with_suffix(output_path.suffix + ".tmp")
        with temporary_output.open("w", encoding="utf-8", newline="\n") as output:
            output.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            output.write('<tv generator-info-name="ETV compact XMLTV">\n')
            for fragment in channel_fragments:
                append_file(fragment, output)
            for fragment in programme_fragments:
                append_file(fragment, output)
            output.write("</tv>\n")
        temporary_output.replace(output_path)

    json_path = output_path.with_name("guide.json")
    json_programmes = write_json_guide(output_path, json_path, now)
    print(f"JSON guide ready: {json_programmes} programmes -> {json_path}")

    return {
        "sources_configured": len(sources),
        "sources_valid": valid_sources,
        "channels": total_channels,
        "programmes": total_programmes,
        "json_programmes": json_programmes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--ids", type=Path, default=DEFAULT_IDS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--past-hours",
        type=int,
        default=PAST_HOURS,
        help=f"hours of past programmes to keep (default {PAST_HOURS})",
    )
    parser.add_argument(
        "--future-hours",
        type=int,
        default=FUTURE_HOURS,
        help=f"hours of future programmes to keep (default {FUTURE_HOURS})",
    )
    args = parser.parse_args()
    try:
        stats = build(
            args.sources,
            args.ids,
            args.output,
            past_hours=args.past_hours,
            future_hours=args.future_hours,
        )
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 1
    print(
        f"Guide ready: {stats['sources_valid']}/{stats['sources_configured']} valid sources, "
        f"{stats['channels']} channel definitions, {stats['programmes']} XML programmes, "
        f"{stats['json_programmes']} JSON programmes -> {args.output.parent / 'guide.json'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
