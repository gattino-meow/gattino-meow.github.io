import asyncio
import importlib.util
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import httpx

# --- CONFIGURAZIONE ---
CHANNELS_JS_URL = "https://guidatv-omega.vercel.app/channels.js"
BASE_GUIDES_URL = "https://guidatv-omega.vercel.app/output/guides/"
OUTPUT_DIR = Path("Archivio")
INDEX_FILENAME = Path("index_structure.json")
MAX_WORKERS = 30
MAX_RETRIES = 5

# Dimensione del blocco dei giorni (puoi impostarlo a 14, 45, 75, ecc.)
BLOCK_DAYS = 120

# --- COSTANTI E REGEX PRE-COMPILATE ---
ROME_TZ = ZoneInfo("Europe/Rome")
HAS_H2 = importlib.util.find_spec("h2") is not None

SANITIZE_REGEX = re.compile(r'[\\/*?:"<>|]')
BLOCK_HEADER_REGEX = re.compile(r'^={50}\n📅 DATA: (\d{4}-\d{2}-\d{2})\n={50}\n', re.MULTILINE)
SINGLE_DAY_FILE_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}\.txt$')
BLOCK_FILE_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}_to_\d{4}-\d{2}-\d{2}\.txt$')
OLD_DAY_HEADER_REGEX = re.compile(r'^Guida TV per .*? - \d{4}-\d{2}-\d{2}\n={50}\n')
JS_OBJECT_REGEX = re.compile(r'\{(.*?)\}', re.DOTALL)
JS_FIELD_REGEXES = {
    key: re.compile(rf'["\']?{key}["\']?\s*:\s*["\'](.*?)["\']')
    for key in ("name", "site_id", "alt")
}
JS_CHN_REGEX = re.compile(r'["\']?chn["\']?\s*:\s*["\']?(\d+)["\']?')
SKY_REGEX = re.compile(r'\bS\d+\s*E?p?\d+', re.IGNORECASE)
EVENT_TIME_REGEX = re.compile(r'^.{2,5}\s*-\s*.{2,5}\s*-')


def sanitize_filename(name):
    name = SANITIZE_REGEX.sub('', name)
    return name.strip()


def atomic_write_text(file_path, content):
    """Scrive il contenuto su file in modo atomico tramite file temporaneo."""
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=file_path.parent,
        prefix=f".{file_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
            f.write(content)
        os.replace(tmp_path, file_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# --- GESTIONE DEI BLOCCHI DI GIORNI ---

def get_day_block(date_str):
    """Calcola il blocco di giorni (basato su BLOCK_DAYS) a cui appartiene una data."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    doy = dt.timetuple().tm_yday  # Giorno dell'anno (1-365/366)
    block_idx = (doy - 1) // BLOCK_DAYS

    start_dt = dt.replace(month=1, day=1) + timedelta(days=block_idx * BLOCK_DAYS)
    end_dt = start_dt + timedelta(days=BLOCK_DAYS - 1)

    # Impedisce lo sforamento nell'anno successivo
    if end_dt.year > start_dt.year:
        end_dt = start_dt.replace(month=12, day=31)

    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = end_dt.strftime("%Y-%m-%d")

    return f"{start_str}_to_{end_str}.txt"


def parse_block_file(text):
    """Divide il file a blocchi in un dizionario { 'YYYY-MM-DD': 'Testo del giorno' }."""
    days = {}
    parts = BLOCK_HEADER_REGEX.split(text)

    for i in range(1, len(parts), 2):
        date_str = parts[i]
        content = parts[i + 1].strip()
        days[date_str] = content
    return days


def save_block_file(file_path, days_dict):
    """Salva il dizionario dei giorni nel formato a blocchi con il separatore grafico."""
    final_text = []
    for date_str in sorted(days_dict.keys()):
        header = f"{'='*50}\n📅 DATA: {date_str}\n{'='*50}\n"
        final_text.append(header + days_dict[date_str] + "\n\n")

    atomic_write_text(file_path, "".join(final_text).strip() + "\n")


# --- MIGRAZIONE E RIORGANIZZAZIONE ARCHIVIO ---

def compact_old_files():
    """
    Riorganizza l'archivio eliminando le sottocartelle Anno/Mese e i vecchi file.
    Inoltre, se si cambia BLOCK_DAYS, ripartiziona automaticamente i giorni dei vecchi blocchi
    nei nuovi intervalli corretti. Sposta tutto direttamente sotto Archivio/Canale/.
    """
    print("Verifica e riorganizzazione della struttura dell'archivio...")
    files_migrated = 0
    pending_writes = {}
    files_to_remove = set()

    for root, _, files in os.walk(OUTPUT_DIR, topdown=False):
        root_path = Path(root)
        rel_path = root_path.relative_to(OUTPUT_DIR)
        if rel_path == Path("."):
            continue

        parts = rel_path.parts
        channel_name = parts[0]
        target_folder = OUTPUT_DIR / channel_name

        for file in files:
            if not file.endswith('.txt'):
                continue

            file_path = root_path / file

            # Caso 1: Vecchio file singolo (es. 2025-07-08.txt)
            if SINGLE_DAY_FILE_REGEX.match(file):
                date_str = file[:10]
                target_file = target_folder / get_day_block(date_str)

                content = file_path.read_text(encoding='utf-8')
                content = OLD_DAY_HEADER_REGEX.sub('', content).strip()

                pending_writes.setdefault(target_file, {})[date_str] = content
                files_to_remove.add(file_path)
                files_migrated += 1

            # Caso 2: Qualsiasi file a blocchi (es. 2025-07-01_to_2025-07-14.txt)
            elif BLOCK_FILE_REGEX.match(file):
                file_content = file_path.read_text(encoding='utf-8')
                incoming_days = parse_block_file(file_content)
                if not incoming_days:
                    files_to_remove.add(file_path)
                    continue

                is_nested = len(parts) > 1
                wrong_dates = {d for d in incoming_days if get_day_block(d) != file}

                if is_nested:
                    for d_str, d_content in incoming_days.items():
                        target_file = target_folder / get_day_block(d_str)
                        pending_writes.setdefault(target_file, {})[d_str] = d_content
                    files_to_remove.add(file_path)
                    files_migrated += 1
                elif wrong_dates:
                    valid_days = {d: c for d, c in incoming_days.items() if d not in wrong_dates}
                    for d_str in wrong_dates:
                        target_file = target_folder / get_day_block(d_str)
                        pending_writes.setdefault(target_file, {})[d_str] = incoming_days[d_str]

                    if valid_days:
                        save_block_file(file_path, valid_days)
                    else:
                        files_to_remove.add(file_path)
                    files_migrated += 1

    # Scrive ogni file di destinazione una sola volta
    for target_file, new_days in pending_writes.items():
        block_days = {}
        if target_file.exists() and target_file not in files_to_remove:
            block_days = parse_block_file(target_file.read_text(encoding='utf-8'))
        block_days.update(new_days)
        save_block_file(target_file, block_days)
        files_to_remove.discard(target_file)

    for file_path in files_to_remove:
        try:
            file_path.unlink(missing_ok=True)
        except OSError as e:
            print(f"Avviso: impossibile rimuovere {file_path}: {e}")

    for root, _, _ in os.walk(OUTPUT_DIR, topdown=False):
        root_path = Path(root)
        if root_path == OUTPUT_DIR:
            continue
        try:
            if not any(root_path.iterdir()):
                root_path.rmdir()
        except OSError:
            pass

    if files_migrated > 0:
        print(f"Struttura semplificata. Spostati e ripartizionati {files_migrated} file.")


# --- UTILITY CORE E AGGIORNAMENTO INTELLIGENTE ---

async def get_channels_list(client):
    print(f"Scarico la lista canali da: {CHANNELS_JS_URL}")
    try:
        resp = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.get(CHANNELS_JS_URL, timeout=15.0)
                resp.raise_for_status()
                break
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                    raise
            except httpx.RequestError:
                if attempt == MAX_RETRIES - 1:
                    raise
            await asyncio.sleep(1.0 * (2 ** attempt))

        content = resp.text
        channels = []

        for match in JS_OBJECT_REGEX.finditer(content):
            block = match.group(1)

            def extract(key):
                m = JS_FIELD_REGEXES[key].search(block)
                return m.group(1) if m else None

            name = extract("name")
            site_id = extract("site_id")
            alt = extract("alt")
            chn_match = JS_CHN_REGEX.search(block)
            chn = int(chn_match.group(1)) if chn_match else None

            if name and site_id:
                channels.append({"name": name, "site_id": site_id, "json_suffix": "", "chn": chn})
                if alt == "Y":
                    channels.append({
                        "name": f"{name} (Fonte alternativa)",
                        "site_id": site_id,
                        "json_suffix": "ALT",
                        "chn": chn,
                    })

        print(f"Trovati {len(channels)} canali nel file JS.")
        return channels
    except (httpx.HTTPError, ValueError) as e:
        print(f"Errore critico durante l'analisi del file canali: {e}")
        return []


def get_synopsis(p):
    return p.get('eventSynopsis') or p.get('description') or p.get('synopsis') or ''


def get_best_title(program):
    main_title = program.get('eventTitle') or program.get('title') or ''
    epg_title = program.get('epgEventTitle') or ''
    content_obj = program.get('content', {})
    content_title = content_obj.get('contentTitle') if isinstance(content_obj, dict) else ''

    candidates = [t for t in [epg_title, content_title, main_title] if t]
    sky_format_title = next((t for t in candidates if SKY_REGEX.search(t)), None)

    if sky_format_title:
        return sky_format_title

    best = main_title
    for c in candidates:
        if len(c) > len(best):
            best = c
    return best if best else "Titolo sconosciuto"


def format_time(iso_date_str):
    try:
        if iso_date_str.endswith('Z'):
            iso_date_str = iso_date_str[:-1] + '+00:00'
        dt = datetime.fromisoformat(iso_date_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone(ROME_TZ)
        return dt.strftime('%H:%M')
    except (ValueError, TypeError, AttributeError):
        return "??"


def analyze_schedule_text(text):
    blocks = text.split('-' * 50)
    events = []
    for block in blocks:
        lines = [l.strip() for l in block.strip().split('\n') if l.strip()]
        t_line = next((l for l in lines if EVENT_TIME_REGEX.match(l)), None)
        if t_line:
            events.append({'title_line': t_line, 'has_synopsis': len(lines) > lines.index(t_line) + 1})
    return events


def should_update(old_text, new_text):
    if old_text == new_text:
        return False
    old_e, new_e = analyze_schedule_text(old_text), analyze_schedule_text(new_text)
    if not old_e or len(new_e) > len(old_e):
        return True
    if len(new_e) < len(old_e):
        return False
    if [e['title_line'] for e in old_e] != [e['title_line'] for e in new_e]:
        return True
    old_syn = sum(1 for e in old_e if e['has_synopsis'])
    new_syn = sum(1 for e in new_e if e['has_synopsis'])
    return new_syn >= old_syn


# ------------------------------------------------

def _save_channel_data(safe_name, data):
    if not data or 'events_by_date' not in data:
        return f"ERR: {safe_name} (Dati non disponibili)"

    try:
        blocks_data = {}  # filename -> { date_str: new_content }
        days_updated = 0
        days_created = 0

        folder = OUTPUT_DIR / safe_name

        # Data di riferimento odierna per calcolare i 20 giorni di limite
        today = datetime.now(ROME_TZ).date()

        # 1. Genera il testo giornaliero raggruppando per file a blocchi
        for date_str, programs in data['events_by_date'].items():
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except (ValueError, TypeError):
                continue

            programs.sort(key=lambda x: x.get('starttime') or x.get('start') or '')
            lines = []
            for prog in programs:
                start = prog.get('starttime') or prog.get('start')
                end = prog.get('endtime') or prog.get('end')
                if not start or not end:
                    continue
                lines.append(f"{format_time(start)} - {format_time(end)} - {get_best_title(prog)}")
                syn = get_synopsis(prog)
                if syn:
                    lines.append(syn)
                lines.append("-" * 50)

            day_text = "\n".join(lines)
            filename = get_day_block(date_str)

            blocks_data.setdefault(filename, {})[date_str] = day_text

        # 2. Aggiorna in modo intelligente i file a blocchi esistenti (con blocco dei 20 giorni)
        for filename, days_dict in blocks_data.items():
            file_path = folder / filename
            folder.mkdir(parents=True, exist_ok=True)

            existing_days = {}
            if file_path.exists():
                existing_days = parse_block_file(file_path.read_text(encoding='utf-8'))

            file_changed = False
            for date_str, new_day_text in days_dict.items():
                try:
                    date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
                    is_old_day = (today - date_obj).days > 20
                except (ValueError, TypeError):
                    is_old_day = False

                if date_str not in existing_days:
                    # Se il giorno non esiste ancora sull'archivio, lo scrive (per evitare buchi)
                    existing_days[date_str] = new_day_text
                    file_changed = True
                    days_created += 1
                else:
                    # Se il giorno esiste ed è più vecchio di 20 giorni, lo ignora (rimane così com'è)
                    if is_old_day:
                        continue

                    # Altrimenti, verifica la presenza di aggiornamenti validi
                    if should_update(existing_days[date_str], new_day_text):
                        existing_days[date_str] = new_day_text
                        file_changed = True
                        days_updated += 1

            if file_changed:
                save_block_file(file_path, existing_days)

        return f"OK: {safe_name} ({days_created} giorni creati, {days_updated} aggiornati)"
    except (OSError, ValueError, TypeError, KeyError) as e:
        return f"ERR: {safe_name} ({e})"


async def process_channel(client, sem, channel):
    site_id, suffix, raw_name = channel['site_id'], channel['json_suffix'], channel['name']
    safe_name = sanitize_filename(raw_name)
    json_url = f"{BASE_GUIDES_URL}{site_id}{suffix}.json"

    data = None
    async with sem:
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.get(json_url, timeout=10.0)
                if resp.status_code == 404:
                    return f"SKIP: {safe_name}"
                resp.raise_for_status()
                data = resp.json()
                break
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                    return f"ERR: {safe_name} (HTTP {e.response.status_code})"
            except (httpx.RequestError, ValueError):
                if attempt == MAX_RETRIES - 1:
                    return f"ERR: {safe_name} (Dati non disponibili)"
            await asyncio.sleep(1.0 * (2 ** attempt))

    if not data or 'events_by_date' not in data:
        return f"ERR: {safe_name} (Dati non disponibili)"

    return await asyncio.to_thread(_save_channel_data, safe_name, data)


def generate_index_json(channels=None):
    print("Aggiornamento indice...")

    lcn_sort_map = {}
    for idx, ch in enumerate(channels or []):
        safe_name = sanitize_filename(ch['name'])
        chn = ch.get('chn')
        sort_key = (chn if chn is not None else float('inf'), idx, safe_name.casefold())
        lcn_sort_map.setdefault(safe_name, sort_key)

    channel_entries = []
    for entry in OUTPUT_DIR.iterdir():
        if entry.is_dir():
            channel_name = entry.name
            txt_files = sorted(
                f.name for f in entry.iterdir()
                if f.is_file() and f.suffix == '.txt'
            )
            if txt_files:
                channel_entries.append((channel_name, txt_files))

    channel_entries.sort(
        key=lambda item: lcn_sort_map.get(
            item[0],
            (float('inf'), float('inf'), item[0].casefold())
        )
    )

    index = {
        "_meta": {
            "last_saved": datetime.now(ROME_TZ).isoformat()
        }
    }
    for channel_name, txt_files in channel_entries:
        index[channel_name] = txt_files

    atomic_write_text(INDEX_FILENAME, json.dumps(index, ensure_ascii=False, indent=2))


async def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    compact_old_files()

    sem = asyncio.Semaphore(MAX_WORKERS)
    limits = httpx.Limits(max_connections=MAX_WORKERS, max_keepalive_connections=MAX_WORKERS)

    async with httpx.AsyncClient(http2=HAS_H2, limits=limits) as client:
        channels = await get_channels_list(client)
        if not channels:
            return

        print(f"Elaborazione in corso in modalità async (max {MAX_WORKERS} richieste simultanee)...")
        tasks = [process_channel(client, sem, ch) for ch in channels]
        for coro in asyncio.as_completed(tasks):
            r = await coro
            if "OK" in r and "(0 giorni creati, 0 aggiornati)" not in r:
                print(r)
            elif "ERR" in r:
                print(r)

    generate_index_json(channels)
    print("Aggiornamento indice completato. Finito.")


if __name__ == "__main__":
    asyncio.run(main())
