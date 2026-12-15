import asyncio
import os
import requests
import hashlib
import html as html_lib
import sys
from datetime import timezone
from zoneinfo import ZoneInfo
import re
import json
from datetime import datetime
from collections import defaultdict
from playwright.async_api import async_playwright
from bs4 import BeautifulSoup
from icalendar import Calendar, Event
import pytz
from pathlib import Path
from datetime import timedelta

UTC = timezone.utc

def now_iso():
    return datetime.now(UTC).isoformat(timespec='seconds')

def validate_ics(payload, expected_count):
    cal = Calendar.from_ical(payload)
    events = list(cal.walk('VEVENT'))
    if len(events) != expected_count:
        raise ValueError(f'ICS: {len(events)} событий вместо {expected_count}')
    seen = set()
    for ev in events:
        for field in ('UID', 'DTSTAMP', 'DTSTART', 'DTEND', 'SUMMARY'):
            if field not in ev:
                raise ValueError(f'ICS: отсутствует {field}')
        uid = str(ev['UID'])
        if uid in seen:
            raise ValueError(f'ICS: повтор UID {uid}')
        seen.add(uid)
        start, end = ev.decoded('DTSTART'), ev.decoded('DTEND')
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError(f'ICS: неверное время {uid}')
    return len(events)

def audit_entries(added, removed, changed, checked_at=None):
    at = checked_at or now_iso()
    entries = []
    for kind, items in (('added', added), ('removed', removed)):
        for ev in items:
            entries.append({'checked_at': at, 'type': kind, 'event': ev})
    for ev, differences in changed:
        entries.append({'checked_at': at, 'type': 'changed', 'event': ev, 'differences': differences})
    return entries

def read_json(path, default):
    p = Path(path)
    return json.loads(p.read_text(encoding='utf-8')) if p.exists() else default

def atomic_write(path, data, binary=False):
    p = Path(path)
    temp = p.with_name(p.name + '.tmp')
    if binary:
        temp.write_bytes(data)
    else:
        temp.write_text(data, encoding='utf-8')
    os.replace(temp, p)

def stale_status(health, now=None, hours=6):
    now = now or datetime.now(UTC)
    last = health.get('last_success')
    if not last:
        return False
    then = datetime.fromisoformat(last.replace('Z', '+00:00'))
    return now - then > timedelta(hours=hours)


# === ВАШИ НАСТРОЙКИ ===
DEPARTMENT = "Бакалавриат"
MAJOR = "Логистика"
def course_for_date(now):
    academic_year = now.year if now.month >= 9 else now.year - 1
    return f"{max(1, academic_year - 2026 + 1)} курс"

COURSE = os.getenv("GTIFEM_COURSE", course_for_date(datetime.now(ZoneInfo('Europe/Moscow'))))
GROUP = "6661"

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')

# Словарь для жесткой привязки времени к номеру пары
TIME_TO_SLOT = {
    "09:30": 1,
    "11:30": 2,
    "14:00": 3,
    "16:00": 4,
    "18:00": 5,
    "20:00": 6
}

MONTHS_ORDER = [
    "сентябрь", "октябрь", "ноябрь", "декабрь",
    "январь", "февраль", "март", "апрель", "май", "июнь"
]

def send_telegram(message):
    print(f" Отправка в Telegram...")
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ Токены Telegram не найдены!")
        return False
    
    chat_ids = [cid.strip() for cid in TELEGRAM_CHAT_ID.split(',')]
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {"text": message, "parse_mode": "HTML"}
    
    success_count = 0
    for chat_id in chat_ids:
        data["chat_id"] = chat_id
        try:
            response = requests.post(url, data=data, timeout=10)
            if response.status_code == 200:
                print(f"✅ Уведомление успешно отправлено пользователю {chat_id}")
                success_count += 1
            else:
                print(f"❌ Ошибка API для {chat_id}: {response.status_code} - {response.text}")
        except Exception as e:
            print(f"❌ Ошибка сети для {chat_id}: {e}")
            
    return success_count > 0

def get_semester_months(now=None):
    now = now or datetime.now(ZoneInfo('Europe/Moscow'))
    # Previous month through next June (or upcoming academic year in summer).
    end_year = now.year + (now.month >= 7)
    result = []
    for offset in range(-1, 11):
        y, m = divmod(now.year * 12 + now.month - 1 + offset, 12)
        m += 1
        if (y, m) > (end_year, 6):
            break
        if m not in (7, 8):
            result.append((MONTHS_ORDER[(m-9)%12], y))
    return result


def event_month(event):
    dt = datetime.strptime(event['date'], '%d.%m.%Y')
    return dt.year, dt.month


def active_month_keys(months_info):
    return {(year, (MONTHS_ORDER.index(month) + 8) % 12 + 1) for month, year in months_info}


def merge_schedule(old_events, fresh_events, months_info, successfully_loaded):
    """Preserve history and months that could not be fetched; update fetched months only."""
    fetched = {(year, (MONTHS_ORDER.index(month) + 8) % 12 + 1) for month, year in successfully_loaded}
    if not fetched or not fresh_events:
        raise RuntimeError('Ни один месяц не загружен: публикация отменена')
    retained = [e for e in old_events if event_month(e) not in fetched]
    previous_fetched = [e for e in old_events if event_month(e) in fetched]
    current_fetched = [e for e in fresh_events if event_month(e) in fetched]
    added, removed, changed = get_diff(previous_fetched, current_fetched)
    combined = retained + current_fetched
    combined.sort(key=lambda e: (datetime.strptime(e['date'], '%d.%m.%Y'), e['time_start'], e.get('title', '')))
    return combined, added, removed, changed


def event_uid(ev):
    """Stable across subject, room and teacher edits."""
    raw = f"{GROUP}|{ev['date']}|{ev['time_start']}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24] + '@gtifem-schedule'


def build_calendar(events):
    cal = Calendar()
    cal.add('prodid', '-//GTIFEM Schedule//RU')
    cal.add('version', '2.0')
    cal.add('x-wr-calname', f'ФЭМ - {GROUP}')
    cal.add('x-wr-timezone', 'Europe/Moscow')
    tz = ZoneInfo('Europe/Moscow')
    seen = set()
    for ev in events:
        uid = event_uid(ev)
        if uid in seen:
            raise ValueError(f'Два занятия с одним UID: {uid}; нужна поддержка подгрупп')
        seen.add(uid)
        event = Event()
        event.add('uid', uid)
        event.add('summary', ev['title'])
        event.add('location', ev.get('room', ''))
        event.add('description', ev.get('teacher') or 'Преподаватель не указан')
        start = datetime.strptime(f"{ev['date']} {ev['time_start']}", '%d.%m.%Y %H:%M').replace(tzinfo=tz)
        end = datetime.strptime(f"{ev['date']} {ev['time_end']}", '%d.%m.%Y %H:%M').replace(tzinfo=tz)
        if end <= start:
            raise ValueError(f'Неверный интервал занятия: {ev}')
        event.add('dtstamp', datetime.fromisoformat(ev['_modified']))
        event.add('last-modified', datetime.fromisoformat(ev['_modified']))
        event.add('sequence', ev.get('_sequence', 0))
        event.add('dtstart', start)
        event.add('dtend', end)
        cal.add_component(event)
    return cal.to_ical()


def parse_subject_name(subject_full):
    match = re.search(r'\((лек|пр|лаб)\)', subject_full, re.IGNORECASE)
    if match:
        return subject_full[:match.start()].strip(), match.group(1).upper()
    return subject_full, ""

def extract_teacher_from_cell(cell):
    cell_html = str(cell)
    match = re.search(r'<div class="aud">.*?</div>\s*(.*?)\s*<div class="number">', cell_html, re.DOTALL)
    if match:
        teacher = BeautifulSoup(match.group(1), 'html.parser').get_text(' ', strip=True).strip('"').strip()
        if teacher and teacher not in ['. .', '']:
            return teacher
    return ""

async def js_click_by_text(page, text):
    try:
        result = await page.evaluate("""
            (target) => {
                const elements = Array.from(document.querySelectorAll('a'));
                const match = elements.find(el => el.textContent.trim().toLowerCase() === target.toLowerCase() && el.offsetParent !== null);
                if (match) { match.click(); return true; }
                const anyMatch = elements.find(el => el.textContent.trim().toLowerCase() === target.toLowerCase());
                if (anyMatch) { anyMatch.click(); return true; }
                return false;
            }
        """, text)
        if result:
            print(f"✅ Клик: {text}")
        else:
            print(f"️ Не найден: {text}")
        return result
    except Exception as e:
        print(f"❌ Ошибка клика: {e}")
        return False

async def wait_for_visible_elements(page, selector, timeout=10000):
    try:
        await page.wait_for_function("""
            (sel) => {
                const elements = document.querySelectorAll(sel);
                return Array.from(elements).some(el => el.offsetParent !== null);
            }
        """, selector, timeout=timeout)
        return True
    except:
        return False

def parse_month_html(html, month_ui, year):
    soup = BeautifulSoup(html, 'html.parser')
    table = soup
    if not table:
        print(f"⚠️ Таблица не найдена для месяца {month_ui}")
        return []
    
    schedule_cells = table.find_all('td', attrs={'data-group': GROUP, 'data-month': month_ui})
    
    if not schedule_cells: 
        print(f"⚠️ Расписание для {month_ui} пустое или не загрузилось (найдено ячеек: {len(schedule_cells)})")
        return []
    
    print(f"🔍 {month_ui}: найдено ячеек: {len(schedule_cells)}")
    
    events_by_date = defaultdict(list)
    
    for cell in schedule_cells:
        try:
            data_day = cell.get('data-day', '')
            data_time = cell.get('data-time', '')
            
            subject_div = cell.find('div', class_='subject')
            aud_div = cell.find('div', class_='aud')
            subject_full = subject_div.get_text(strip=True) if subject_div else ""
            
            # Извлекаем аудиторию
            room = ""
            if aud_div:
                b_tag = aud_div.find('b')
                room = b_tag.get_text(strip=True) if b_tag else aud_div.get_text(strip=True)
            
            # ✅ ПРОВЕРКА НА ОНЛАЙН
            cell_html = str(cell).lower()
            if 'онлайн' in cell_html:
                room = 'Онлайн'
            
            teacher = extract_teacher_from_cell(cell)
            
            if not subject_full or subject_full in [". .", ""]:
                continue
            
            time_parts = data_time.replace(' ', '').split('-') if data_time else []
            if len(time_parts) != 2:
                time_match = re.search(r'(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})', cell.get_text(strip=True))
                if time_match:
                    time_parts = [time_match.group(1), time_match.group(2)]
                else:
                    raise ValueError(f'Неверное время: {data_time}')
            
            if not data_day.isdigit():
                raise ValueError(f'Нет номера дня: {data_day!r}')
            day = int(data_day)
            month_map = {
                'сентября': '09', 'октября': '10', 'ноября': '11', 'декабря': '12',
                'января': '01', 'февраля': '02', 'марта': '03', 'апреля': '04', 'мая': '05', 'июня': '06',
                'сентябрь': '09', 'октябрь': '10', 'ноябрь': '11', 'декабрь': '12',
                'январь': '01', 'февраль': '02', 'март': '03', 'апрель': '04', 'май': '05', 'июнь': '06'
            }
            month_num = month_map.get(month_ui.lower())
            if month_num is None:
                raise ValueError(f'Неизвестный месяц: {month_ui}')
            datetime(year, int(month_num), day)
            date_fmt = f"{day:02d}.{month_num}.{year}"
            
            subject_name, subject_type = parse_subject_name(subject_full)
            
            events_by_date[date_fmt].append({
                "time_start": time_parts[0],
                "time_end": time_parts[1],
                "subject_name": subject_name,
                "subject_type": subject_type,
                "room": room,
                "teacher": teacher,
                "month_ui": month_ui
            })
        except Exception as e:
            raise ValueError(f"Ошибка парсинга ячейки: {e}") from e
    
    final_events = []
    for date_fmt, day_events in events_by_date.items():
        day_events.sort(key=lambda x: x['time_start'])
        
        for event in day_events:
            slot_number = TIME_TO_SLOT.get(event['time_start'], 0)
            
            if slot_number > 0:
                title = f"{slot_number}. {event['subject_type']} {event['subject_name']}" if event['subject_type'] else f"{slot_number}. {event['subject_name']}"
            else:
                title = f"{event['subject_type']} {event['subject_name']}" if event['subject_type'] else event['subject_name']
                
            final_events.append({
                "date": date_fmt,
                "time_start": event['time_start'],
                "time_end": event['time_end'],
                "title": title,
                "subject_name": event['subject_name'],
                "subject_type": event['subject_type'],
                "room": event['room'],
                "teacher": event['teacher'],
                "month_ui": event['month_ui']
            })
    
    return final_events

def get_diff(old_list, new_list):
    old_dict = {(e['date'], e['time_start']): e for e in old_list}
    new_dict = {(e['date'], e['time_start']): e for e in new_list}
    
    added, removed, changed = [], [], []
    
    for key, new_e in new_dict.items():
        if key not in old_dict:
            added.append(new_e)
        else:
            old_e = old_dict[key]
            diffs = []
            if old_e.get('subject_name') != new_e.get('subject_name'):
                diffs.append(f"Предмет: {old_e.get('subject_name')} ➡️ {new_e.get('subject_name')}")
            if old_e.get('room') != new_e.get('room'):
                diffs.append(f"Аудитория: {old_e.get('room')} ➡️ {new_e.get('room')}")
            if old_e.get('time_end') != new_e.get('time_end'):
                diffs.append(f"Окончание: {old_e.get('time_end')} ➡️ {new_e.get('time_end')}")
            if old_e.get('title') != new_e.get('title') and old_e.get('subject_name') == new_e.get('subject_name'):
                diffs.append(f"Тип/название: {old_e.get('title')} ➡️ {new_e.get('title')}")
            if old_e.get('teacher') != new_e.get('teacher'):
                diffs.append(f"Преподаватель: {old_e.get('teacher')} ➡️ {new_e.get('teacher')}")
            if diffs:
                changed.append((new_e, diffs))
    
    for key, old_e in old_dict.items():
        if key not in new_dict:
            removed.append(old_e)
    
    added.sort(key=lambda x: (x['date'], x['time_start']))
    removed.sort(key=lambda x: (x['date'], x['time_start']))
    changed.sort(key=lambda x: (x[0]['date'], x[0]['time_start']))
    
    return added, removed, changed

def format_telegram_message(added, removed, changed, months_info):
    month_names = ", ".join([m.capitalize() for m, y in months_info[:3]])
    if len(months_info) > 3:
        month_names += f" и ещё {len(months_info) - 3} мес."
    
    msg = f" <b>Изменения в расписании ({month_names})</b>\n\n"
    
    def group_by_month(events):
        groups = defaultdict(list)
        for ev in events:
            groups[ev.get('month_ui', 'неизвестно')].append(ev)
        return groups
    
    if added:
        msg += "➕ <b>Добавлено:</b>\n"
        for month, events in group_by_month(added).items():
            msg += f"  <i>{month.capitalize()}:</i>\n"
            for ev in events[:5]:
                teacher_info = f" ({ev['teacher']})" if ev.get('teacher') else ""
                msg += f"  • {ev['date']} в {ev['time_start']}: {ev['title']} (ауд. {ev['room']}{teacher_info})\n"
            if len(events) > 5:
                msg += f"  ... и ещё {len(events) - 5} пар\n"
        msg += "\n"
    
    if removed:
        msg += "➖ <b>Отменено:</b>\n"
        for month, events in group_by_month(removed).items():
            msg += f"  <i>{month.capitalize()}:</i>\n"
            for ev in events[:5]:
                msg += f"  • {ev['date']} в {ev['time_start']}: {ev['title']}\n"
            if len(events) > 5:
                msg += f"  ... и ещё {len(events) - 5} пар\n"
        msg += "\n"
    
    if changed:
        msg += "🔄 <b>Изменено:</b>\n"
        for new_e, diffs in changed[:10]:
            msg += f"• {new_e['date']} в {new_e['time_start']} ({new_e.get('month_ui', '')}):\n"
            for d in diffs:
                msg += f"  {d}\n"
        if len(changed) > 10:
            msg += f"... и ещё {len(changed) - 10} изменений\n"
        msg += "\n"
    
    if len(msg) > 4000:
        msg = msg[:3900] + "\n... (слишком много изменений, проверьте сайт вручную)"
    
    return msg


STATE_PATH = 'health.json'

def save_state(state):
    atomic_write(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + '\n')

def month_key(month, year):
    return f"{year:04d}-{(MONTHS_ORDER.index(month)+8)%12+1:02d}"

def signature(events):
    return hashlib.sha256(json.dumps(sorted(events, key=event_uid), sort_keys=True, ensure_ascii=False).encode()).hexdigest()

def reconcile(old, fresh, loaded, state, now):
    accepted = []
    pending = state.setdefault('pending_removals', {})
    status = state.setdefault('months', {})
    for month, year in loaded:
        key = month_key(month, year)
        ym = tuple(map(int, key.split('-')))
        if (now.year-ym[0])*12 + now.month-ym[1] >= 2:
            continue
        before = [e for e in old if event_month(e)==ym]
        after = [e for e in fresh if event_month(e)==ym]
        if not after:
            continue
        if len({event_uid(e) for e in after}) != len(after):
            raise ValueError('Повторяющиеся занятия: '+key)
        removed = set(map(event_uid,before))-set(map(event_uid,after))
        if len(removed)>max(5,len(before)//4):
            sig = signature(after)
            if pending.get(key)!=sig:
                pending[key]=sig
                print('Ожидаем повторного подтверждения массовой отмены: '+key)
                continue
        pending.pop(key,None)
        status[key] = now_iso()
        accepted.append((month,year))
    if not accepted:
        return old, [], [], []
    return merge_schedule(old,fresh,accepted,accepted)

def stamp_events(events, old):
    previous = {event_uid(e):e for e in old}
    for e in events:
        prev = previous.get(event_uid(e), {})
        fields = ('title','room','teacher','time_end','subject_type','subject_name')
        changed = any(e.get(k)!=prev.get(k) for k in fields)
        e['_modified'] = now_iso() if changed or not prev.get('_modified') else prev['_modified']
        e['_sequence'] = int(prev.get('_sequence',0)) + int(bool(prev) and changed)

def queue_message(state, message):
    for chat in dict.fromkeys((TELEGRAM_CHAT_ID or '').split(',')):
        if chat.strip():
            state.setdefault('outbox', []).append({'chat':chat.strip(),'text':message})

def flush_queue(state):
    if not TELEGRAM_BOT_TOKEN:
        return
    remaining = []
    for item in state.get('outbox', []):
        try:
            response = requests.post(f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage', json={'chat_id':item['chat'],'text':item['text']}, timeout=15)
            if not response.ok or not response.json().get('ok'):
                raise RuntimeError('Telegram rejected message')
        except Exception:
            remaining.append(item)
            print('Telegram недоступен, уведомление сохранено')
    state['outbox'] = remaining
    save_state(state)

async def load_month(page, month, year, timeout=40):
    """Wait for stable, nonempty parsed data for the exact group and month."""
    selector = f'td[data-group="{GROUP}"][data-month="{month}"]'
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    previous = None
    last_error = 'Нет ячеек нужного месяца'
    while loop.time() < deadline:
        count = await page.locator(selector).count()
        if count:
            try:
                events = parse_month_html(await page.content(), month, year)
                if events:
                    sig = signature(events)
                    if sig == previous:
                        print(f'✅ {month} {year}: {len(events)} занятий подтверждено')
                        return events
                    previous = sig
                    last_error = 'Ожидаем повторного совпадения данных'
                else:
                    previous = None
                    last_error = f'{count} ячеек, но нет занятий'
            except ValueError as exc:
                previous = None
                last_error = str(exc)
        else:
            previous = None
            last_error = 'Нет ячеек нужного месяца и группы'
        await page.wait_for_timeout(2000)
    raise RuntimeError(f'{month} {year}: {last_error}')


async def main():
    print('🚀 GTIFEM Schedule v2.4.2 (без команд)')
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    months = get_semester_months(now)
    state = read_json(STATE_PATH,{})
    old = read_json('schedule.json',[])
    if not isinstance(old,list):
        raise ValueError('Некорректный JSON')
    if Path('schedule.ics').exists():
        count = len(Calendar.from_ical(Path('schedule.ics').read_bytes()).walk('VEVENT'))
        if count > len(old):
            raise RuntimeError('ICS содержит больше занятий, чем JSON; восстановите согласованные файлы')
    state.setdefault('started',now_iso())
    state['expected'] = sorted({month_key(m,y) for m,y in months if (y,(MONTHS_ORDER.index(m)+8)%12+1)<=(now.year,now.month) and any(event_month(e)==(y,(MONTHS_ORDER.index(m)+8)%12+1) for e in old)} | {f'{now.year:04d}-{now.month:02d}'} if now.month not in (7,8) else set())
    fresh, loaded = [], []
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.goto('https://gtifem.ru/dekanat/raspisanie/', timeout=30000)
            await page.wait_for_timeout(2000)
            await page.evaluate("() => document.querySelectorAll('.sc-widget, .cookie-banner, .modal, .popup').forEach(el => el.remove())")
            for label in (DEPARTMENT, MAJOR, COURSE, GROUP):
                print(f'Выбираем параметр: {label}')
                await page.wait_for_function("""target => Array.from(document.querySelectorAll('a')).some(el => el.textContent.trim().toLowerCase() === target.toLowerCase() && el.getClientRects().length > 0)""", arg=label, timeout=30000)
                if not await js_click_by_text(page, label):
                    raise RuntimeError('Не найден параметр: '+label)
                await page.wait_for_timeout(1500)
            for month,year in months:
                try:
                    if not await js_click_by_text(page,month):
                        continue
                    events = await load_month(page, month, year)
                    fresh.extend(events); loaded.append((month,year))
                except Exception as exc:
                    print(f'{month} {year}: данные сохранены без изменений ({type(exc).__name__}: {exc})')
            await browser.close()
    except Exception as exc:
        print(f'Ошибка загрузки: {type(exc).__name__}: {exc}')
    final, added, removed, changed = reconcile(old,fresh,loaded,state,now)
    if loaded and final:
        stamp_events(final,old)
        payload = build_calendar(final)
        validate_ics(payload,len(final))
        entries = audit_entries(added,removed,changed)
        if entries:
            queue_message(state, f'Изменения расписания {GROUP}: +{len(added)}, −{len(removed)}, изменено {len(changed)}\n' + '\n'.join(f"{kind}: {e['date']} {e['time_start']} {e['title']}" for kind,items in [('Добавлено',added),('Удалено',removed),('Изменено',[e for e,_ in changed])] for e in items)[:3500])
            path=Path('changes.jsonl')
            atomic_write(path,(path.read_text(encoding='utf-8') if path.exists() else '')+''.join(json.dumps(e,ensure_ascii=False)+'\n' for e in entries))
        atomic_write('schedule.ics',payload,binary=True)
        atomic_write('schedule.json',json.dumps(final,ensure_ascii=False,indent=2)+'\n')
        if all(k in state.get('months',{}) and datetime.now(UTC)-datetime.fromisoformat(state['months'][k])<timedelta(hours=6) for k in state['expected']):
            state['last_success']=now_iso()
        print(f'ICS проверен: {len(final)} занятий')
    else:
        print('Нет новых достоверных данных; календарь не изменён')
    save_state(state)
    monitor_main()
    if not loaded:
        raise RuntimeError("Ни один месяц не загружен; календарь сохранён")

def monitor_main():
    state=read_json(STATE_PATH,{})
    state.setdefault('started',now_iso())
    now=datetime.now(UTC)
    alerts=state.setdefault('alerts',{})
    for key in state.get('expected',[]) or ['parser']:
        last=state.get('months',{}).get(key) or state.get('last_success') or state['started']
        if now-datetime.fromisoformat(last)>timedelta(hours=6):
            if alerts.get(key)!=last:
                queue_message(state,f'⚠️ GTIFEM: нет успешной проверки {key} более 6 часов')
                alerts[key]=last
        else:
            alerts.pop(key,None)
    save_state(state)
    flush_queue(state)

if __name__ == '__main__':
    if sys.argv[1:]==['--monitor']:
        monitor_main()
    elif not sys.argv[1:]:
        asyncio.run(main())
    else:
        sys.exit('Usage: python parser.py [--monitor]')
