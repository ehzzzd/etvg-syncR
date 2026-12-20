#!/usr/bin/env python3
"""Build a compact XMLTV for exact M3U tvg-id matches."""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import os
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
FUTURE_HOURS = 18
MAX_DOWNLOAD_WORKERS = 4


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


def build(sources_path: Path, ids_path: Path, output_path: Path, now: datetime | None = None) -> dict[str, int]:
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
    window_start = now - timedelta(hours=PAST_HOURS)
    window_end = now + timedelta(hours=FUTURE_HOURS)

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
                print(f"source {index + 1}/{len(sources)} invalid XMLTV ({type(exc).__name__}); skipped")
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

    return {
        "sources_configured": len(sources),
        "sources_valid": valid_sources,
        "channels": total_channels,
        "programmes": total_programmes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--ids", type=Path, default=DEFAULT_IDS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    try:
        stats = build(args.sources, args.ids, args.output)
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 1
    print(
        f"Guide ready: {stats['sources_valid']}/{stats['sources_configured']} valid sources, "
        f"{stats['channels']} channel definitions, {stats['programmes']} programmes -> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
