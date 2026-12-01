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
COURSE = "1 курс"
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
    """Return (month_name, calendar_year) for the active semester."""
    now = now or datetime.now(ZoneInfo('Europe/Moscow'))
    if 1 <= now.month <= 6:
        return [(m, now.year) for m in MONTHS_ORDER[4:]]
    if now.month in (7, 8):
        return [(m, now.year) for m in MONTHS_ORDER[:4]]
    return [(m, now.year) for m in MONTHS_ORDER[:4]]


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
        event.add('dtstamp', start.astimezone(timezone.utc))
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
        teacher = match.group(1).strip().strip('"').strip()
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
    table = soup.find('table')
    if not table:
        print(f"⚠️ Таблица не найдена для месяца {month_ui}")
        return []
    
    schedule_cells = table.find_all('td', attrs={'data-group': True})
    
    if len(schedule_cells) < 5: 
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
                    continue
            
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

async def main():
    print("🚀 GTIFEM Schedule v2.3 (без команд)")
    months_info = get_semester_months()
    month_names = ", ".join([f"{m} {y}" for m, y in months_info])
    print(f"📅 Парсим семестр: {month_names}")
    
    old_events = []
    if os.path.exists('schedule.json'):
        try:
            with open('schedule.json', 'r', encoding='utf-8') as f:
                content = f.read().strip()
                if content:
                    old_events = json.loads(content)
                    if not isinstance(old_events, list):
                        raise ValueError("schedule.json должен содержать список")
                    print(f"💾 Загружено старое расписание: {len(old_events)} пар")
                else:
                    raise ValueError("Пустой файл schedule.json")
        except Exception as e:
            raise RuntimeError(f"Не удалось прочитать schedule.json, публикация остановлена: {e}") from e
    else:
        if os.path.exists('schedule.ics'):
            raise RuntimeError('Найден schedule.ics без schedule.json: для сохранения истории восстановите JSON перед запуском')
        print("🆕 Это первый запуск, старого расписания нет.")
    
    all_events = []
    successfully_loaded = []
    
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.goto("https://gtifem.ru/dekanat/raspisanie/", timeout=30000)
            await page.wait_for_load_state("networkidle")
            await page.wait_for_timeout(2000)
            
            await page.evaluate("""
                () => { document.querySelectorAll('.sc-widget, .cookie-banner, .modal, .popup').forEach(el => el.remove()); }
            """)
            print("✅ Баннеры удалены")
            
            print("Выбираем параметры...")
            await js_click_by_text(page, DEPARTMENT); await page.wait_for_timeout(1500)
            await js_click_by_text(page, MAJOR); await wait_for_visible_elements(page, ".section.courses ul li a", timeout=10000); await page.wait_for_timeout(1500)
            await js_click_by_text(page, COURSE); await wait_for_visible_elements(page, ".section.groups ul li a", timeout=10000); await page.wait_for_timeout(1500)
            await js_click_by_text(page, GROUP); await wait_for_visible_elements(page, ".section.months ul li a", timeout=10000); await page.wait_for_timeout(1500)
            
            for month_ui, year in months_info:
                print(f"\n📆 Парсим {month_ui} {year}...")
                
                # Проверяем, удался ли клик
                click_success = await js_click_by_text(page, month_ui)
                if not click_success:
                    print(f"️ Пропускаем {month_ui} — не удалось выбрать месяц на сайте")
                    continue
                
                try:
                    await page.wait_for_selector("table", timeout=15000)
                    await page.wait_for_timeout(3000)
                    html = await page.content()
                    month_events = parse_month_html(html, month_ui, year)
                except Exception as exc:
                    print(f"⚠️ {month_ui}: {exc}; старые данные сохранены")
                    continue
                
                if len(month_events) == 0:
                    print(f"⏭️ Пропускаем {month_ui} — расписание ещё не опубликовано")
                    continue
                    
                print(f"✅ {month_ui}: найдено {len(month_events)} пар")
                all_events.extend(month_events)
                successfully_loaded.append((month_ui, year))
                
                await page.wait_for_timeout(1000)
            
            await browser.close()
    
    except Exception as e:
        print(f"❌ Ошибка браузера: {e}")
        raise
    
    print(f"\n📚 Всего найдено пар за семестр: {len(all_events)}")
    
    teachers_found = sum(1 for ev in all_events if ev.get('teacher'))
    print(f"‍🏫 Пар с преподавателями: {teachers_found} из {len(all_events)}")
    
    if old_events and len(successfully_loaded) < len(months_info):
        print('⚠️ Некоторые месяцы не загружены; их прежние события сохранены')
    if not successfully_loaded:
        raise RuntimeError('Не удалось загрузить ни одного месяца, файлы не изменены')

    # Preserve all historical events and failed/unpublished months.
    final_events, added, removed, changed = merge_schedule(
        old_events, all_events, months_info, successfully_loaded
    )
    if not final_events or not all_events:
        raise RuntimeError('Пустое расписание: публикация отменена')
    for key in active_month_keys(successfully_loaded):
        before = sum(event_month(e) == key for e in old_events)
        after = sum(event_month(e) == key for e in final_events)
        if before and before - after > max(5, before // 4):
            raise RuntimeError(f'Подозрительная потеря занятий за {key}: {before} → {after}')
    new_ics_data = build_calendar(final_events)
    validate_ics(new_ics_data, len(final_events))
    print(f"✅ ICS проверен: {len(final_events)} событий")
    is_full_update = False
    if len(all_events) > 0 and len(added) > len(all_events) * 0.5:
        is_full_update = True
    previous_active_count = sum(1 for e in old_events if event_month(e) in active_month_keys(months_info))
    if previous_active_count > 0 and len(removed) > previous_active_count * 0.5:
        is_full_update = True

    # Validate first, then publish. Preserve prior history on failures.
    if old_events and len(removed) > max(5, len(old_events) // 4):
        raise RuntimeError('Подозрительно массовое удаление занятий: публикация остановлена')
    entries = audit_entries(added, removed, changed)
    if entries:
        with open('changes.jsonl', 'a', encoding='utf-8') as f:
            for entry in entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    atomic_write('schedule.ics', new_ics_data, binary=True)
    atomic_write('schedule.json', json.dumps(final_events, ensure_ascii=False, indent=2) + '\n')
    atomic_write('health.json', json.dumps({
        'last_success': now_iso(), 'loaded_months': len(successfully_loaded),
        'expected_months': len(months_info), 'total_events': len(final_events)
    }, ensure_ascii=False, indent=2) + '\n')
    print(f'💾 Сохранено {len(final_events)} событий, включая историю')

    if is_full_update:
        month_names_short = ", ".join([m.capitalize() for m, y in months_info[:3]])
        if len(months_info) > 3:
            month_names_short += f" и др."
        msg = f"🔄 <b>Расписание полностью обновлено ({month_names_short})</b>\n\nГруппа: {GROUP}\nВсего пар в календаре: {len(final_events)}\nПреподавателей указано: {teachers_found}\n\nВремя обновления подписки зависит от календарного приложения."
        send_telegram(msg)
    elif added or removed or changed:
        msg = format_telegram_message(added, removed, changed, months_info)
        send_telegram(msg)
    else:
        print("✅ Изменений не найдено. Уведомление не отправляем.")

STATE_PATH = 'health.json'

def send_alert(token, chat_id, message):
    response = requests.post(
        f'https://api.telegram.org/bot{token}/sendMessage',
        json={'chat_id': chat_id, 'text': message}, timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get('ok'):
        raise RuntimeError(f"Telegram error: {result.get('description')}")

def check_health(health, state):
    """Return an alert and updated state. Re-alert after a new success and outage."""
    stale = stale_status(health)
    previous_success = state.get('last_alerted_success')
    last_success = health.get('last_success')
    if not stale:
        return None, {'last_alerted_success': None}
    if previous_success == last_success:
        return None, state
    return (f'⚠️ GTIFEM Schedule: нет успешного обновления более 6 часов. '
            f'Последняя успешная проверка: {last_success}.'), {'last_alerted_success': last_success}

def monitor_main():
    health = read_json('health.json', {})
    if not health.get('last_success'):
        print('No successful parser run recorded yet; no alert sent.')
        return
    state = health.get('monitor', {})
    message, next_state = check_health(health, state)
    if message:
        token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
        chats = [s.strip() for s in os.environ.get('TELEGRAM_CHAT_ID', '').split(',') if s.strip()]
        if not token or not chats:
            raise RuntimeError('TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not configured')
        for chat in chats:
            send_alert(token, chat, message)
        print('Parser outage alert sent.')
    if next_state != state:
        atomic_write(STATE_PATH, json.dumps({**health, 'monitor': next_state}, ensure_ascii=False, indent=2) + '\n')

if __name__ == "__main__":
    if sys.argv[1:] == ['--monitor']:
        monitor_main()
    elif not sys.argv[1:]:
        asyncio.run(main())
    else:
        sys.exit('Usage: python parser.py [--monitor]')
