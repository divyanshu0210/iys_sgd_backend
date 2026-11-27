"""Read the text layer of supported IRCTC electronic reservation slips."""
import re
from datetime import datetime, date, timedelta


def _station_code(value):
    match = re.search(r'\(([A-Z0-9]{2,6})\)', value or '')
    return match.group(1) if match else ''


def group_ticket_segments(tickets, train_info=None):
    """Group ticket segments that appear to form one continuous train trip."""
    if not tickets:
        return []
    route = (train_info or {}).get('data', {}).get('route', [])
    route_index = {
        str(stop.get('stnCode', '')).upper(): index
        for index, stop in enumerate(route)
        if stop.get('stnCode')
    }
    route_days = {str(stop.get('stnCode', '')).upper(): stop.get('day') for stop in route}
    route_train = str((train_info or {}).get('data', {}).get('trainInfo', {}).get('train_no') or '')

    def position(ticket, key):
        if route_train and str(ticket.get('train_number')) != route_train:
            return None
        return route_index.get(_station_code(ticket.get(key)).upper())

    def run_date(ticket):
        try:
            boarding_date = date.fromisoformat(ticket.get('journey_date') or ticket.get('start_datetime', '')[:10])
        except (ValueError, TypeError):
            return None
        try:
            day = int(route_days.get(_station_code(ticket.get('from_location')).upper()) or 0)
        except (ValueError, TypeError):
            day = 0
        return boarding_date - timedelta(days=day - 1) if day > 0 else boarding_date

    ordered = sorted(
        enumerate(tickets),
        key=lambda item: position(item[1], 'from_location') if position(item[1], 'from_location') is not None else 10**6,
    )
    groups = []
    for original_index, ticket in ordered:
        start = position(ticket, 'from_location')
        end = position(ticket, 'to_location')
        current_date = run_date(ticket)
        placed = None
        for group in reversed(groups):
            previous = group['tickets'][-1]
            same_train = previous.get('train_number') == ticket.get('train_number')
            same_run = not (current_date and group['run_date'] and current_date != group['run_date'])
            if start is not None and end is not None and group['start'] is not None and group['end'] is not None:
                continuous = start <= end and start <= group['end'] and end >= group['start']
            else:
                previous_start = _station_code(previous.get('from_location'))
                previous_end = _station_code(previous.get('to_location'))
                current_start = _station_code(ticket.get('from_location'))
                current_end = _station_code(ticket.get('to_location'))
                continuous = bool(previous_end and current_start and (previous_end == current_start or (previous_start == current_start and previous_end == current_end)))
            if same_train and same_run and continuous:
                placed = group
                break
        if placed is None:
            placed = {'tickets': [], 'indexes': [], 'start': start, 'end': end, 'run_date': current_date}
            groups.append(placed)
        placed['tickets'].append(ticket)
        placed['indexes'].append(original_index)
        if start is not None and end is not None:
            placed['start'] = min(placed['start'], start) if placed['start'] is not None else start
            placed['end'] = max(placed['end'], end) if placed['end'] is not None else end
        if placed['run_date'] is None:
            placed['run_date'] = current_date
        ticket['_route_start'] = start
        ticket['_route_end'] = end

    result = []
    for group_index, group in enumerate(groups, 1):
        group_tickets = group['tickets']
        for ticket in group_tickets:
            ticket['group_number'] = group_index
        result.append({
            'group_number': group_index,
            'ticket_count': len(group_tickets),
            'from_location': group_tickets[0].get('from_location', ''),
            'to_location': max(group_tickets, key=lambda item: item.get('_route_end') if item.get('_route_end') is not None else -1).get('to_location', '') if group['end'] is not None else group_tickets[-1].get('to_location', ''),
            'pnrs': [ticket.get('pnr') for ticket in group_tickets],
            'ticket_indexes': group['indexes'],
        })
    return result


def _normalise_ticket_name(value):
    return re.sub(r'\s+', ' ', (value or '').strip()).casefold()


def parse_ticket_text(text):
    head, marker, remainder = text.partition('Passenger Details')
    if not marker:
        raise ValueError('Passenger details were not found in this ticket.')
    passenger_text = remainder.split('Acronyms:', 1)[0]
    stations = re.findall(r'([A-Z][A-Z .\-]+?) *\(([A-Z0-9]{2,6})\)', head.split('Start Date', 1)[0])
    departure = re.search(r'Departure\*?\s*(\d{1,2}:\d{2})\s+(\d{1,2}-[A-Za-z]{3}-\d{4})', head, re.I)
    arrival = re.search(r'Arrival\*?\s*(\d{1,2}:\d{2})\s+(\d{1,2}-[A-Za-z]{3}-\d{4})', head, re.I)
    train = re.search(r'\b(\d{5})\s*/\s*([A-Z][A-Z0-9 .\-]*?)(?:\s{2,}|\n)', head)
    pnr = re.search(r'\b\d{10}\b', head)
    if len(stations) < 2 or not all((departure, arrival, train, pnr)):
        raise ValueError('Could not reliably read journey details. Check the PDF format.')
    try:
        start = datetime.strptime(f'{departure.group(2)} {departure.group(1)}', '%d-%b-%Y %H:%M')
        end = datetime.strptime(f'{arrival.group(2)} {arrival.group(1)}', '%d-%b-%Y %H:%M')
    except ValueError as exc:
        raise ValueError('Invalid journey date or time.') from exc
    if end < start:
        raise ValueError('Arrival is earlier than departure.')
    passengers = []
    for line in passenger_text.splitlines():
        if not re.match(r'^\s*\d+\.\s+', line):
            continue
        parsed = _parse_passenger_rows(line)
        if len(parsed) != 1:
            raise ValueError('A passenger row could not be read reliably.')
        passengers.append(parsed[0])
    if not passengers:
        raise ValueError('No passenger rows could be read from the ticket.')
    return {
        'from_location': f'{stations[-2][0].strip()} ({stations[-2][1]})',
        'to_location': f'{stations[-1][0].strip()} ({stations[-1][1]})',
        'journey_date': start.date().isoformat(),
        'start_datetime': start.strftime('%Y-%m-%dT%H:%M'),
        'end_datetime': end.strftime('%Y-%m-%dT%H:%M'),
        'train_number': train.group(1), 'train_name': train.group(2).strip(),
        'pnr': pnr.group(), 'passengers': passengers,
    }


def _parse_passenger_rows(text):
    passengers = []
    for line in text.splitlines():
        match = re.match(r'^\s*(\d+)\.\s+(.+?)\s+\d{1,3}\s+[A-Za-z]+\s+(.+?)\s*$', line)
        if not match:
            continue
        serial, name, statuses = match.groups()
        statuses = re.sub(r'\s*/\s*', '/', statuses.strip())
        columns = re.split(r'\s{2,}', statuses, maxsplit=1)
        if len(columns) != 2:
            # Non-layout extraction can collapse column spacing to one space.
            compact = re.match(r'(.+?)\s+(?=(?:CNF|RAC|[A-Z]*WL|CAN|CANCELLED)\b)(.+)$', statuses, re.I)
            if not compact:
                continue
            columns = list(compact.groups())
        booking, current = (re.sub(r'\s*/\s*', '/', value.strip()) for value in columns)
        parts = current.split('/')
        seat = '/'.join(parts[1:]) if parts[0].upper() == 'CNF' and len(parts) >= 3 else ''
        if len(name.strip()) > 255 or len(seat) > 50 or len(passengers) >= 100:
            raise ValueError('Ticket passenger details are too long.')
        passengers.append({
            'serial_number': int(serial),
            'name': name.strip(),
            'booking_status': booking,
            'status': current,
            'seat': seat,
        })
    return passengers


def parse_ticket_document(page_texts):
    """Parse one or more IRCTC ticket slips from PDF page text.

    Combined PDFs commonly contain two pages per ticket: the passenger list
    followed by the fare/instructions continuation page. A normal one-ticket
    PDF is returned as a one-item list for the same caller interface.
    """
    pages = [text or '' for text in page_texts]
    family_pages = [i for i, text in enumerate(pages) if re.search(r'^\s*#\s+Name\s+', text, re.M)]
    if not family_pages:
        return [parse_ticket_text('\n'.join(pages))]

    tickets = []
    for position, page_index in enumerate(family_pages):
        next_index = family_pages[position + 1] if position + 1 < len(family_pages) else len(pages)
        text = '\n'.join(pages[page_index:next_index])
        pnr = re.search(r'\b(\d{10})\b\s+(?:\d{5})\s*/', text)
        train = re.search(
            r'\b(\d{5})\s*/\s*([A-Z][A-Z0-9 .\-]+?)(?=\s+(?:SLEEPER|AC|SECOND|FIRST|CHAIR|EXECUTIVE)|\s{2,}|\n)',
            text,
        )
        start = re.search(r'Start Date\*?\s*(\d{1,2}-[A-Za-z]{3}-\d{4})', text, re.I)
        station_matches = re.findall(
            r'([A-Z][A-Z .\-]+?)\s*\(([A-Z0-9]{2,6})\)',
            text.split('Start Date', 1)[0],
        )
        passengers = _parse_passenger_rows(pages[page_index])
        if not (pnr and train and start and len(station_matches) >= 2 and passengers):
            raise ValueError('Could not reliably read one of the tickets in this PDF.')
        journey_date = datetime.strptime(start.group(1), '%d-%b-%Y').date()
        tickets.append({
            'from_location': f'{station_matches[-2][0].strip()} ({station_matches[-2][1]})',
            'to_location': f'{station_matches[-1][0].strip()} ({station_matches[-1][1]})',
            'journey_date': journey_date.isoformat(),
            'start_datetime': '',
            'end_datetime': '',
            'train_number': train.group(1),
            'train_name': train.group(2).strip(),
            'pnr': pnr.group(1),
            'passengers': passengers,
        })
    return tickets
