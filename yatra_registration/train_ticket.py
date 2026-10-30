"""Read the text layer of supported IRCTC electronic reservation slips."""
import re
from datetime import datetime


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
        match = re.match(r'^\s*\d+\.\s+(.+?)\s{2,}\d{1,3}\s+[A-Za-z]+\s+(\S+)\s+(\S+)', line)
        if not match:
            raise ValueError('A passenger row could not be read reliably.')
        name, _booked, current = match.groups()
        parts = current.split('/')
        # RAC and waitlisted passengers do not necessarily have confirmed seats.
        seat = '/'.join(parts[1:]) if parts[0].upper() == 'CNF' and len(parts) >= 3 else ''
        if len(name.strip()) > 255 or len(seat) > 50 or len(passengers) >= 100:
            raise ValueError('Ticket passenger details are too long.')
        passengers.append({'name': name.strip(), 'status': current, 'seat': seat})
    if not passengers:
        raise ValueError('No passenger rows could be read from the ticket.')
    return {
        'from_location': f'{stations[-2][0].strip()} ({stations[-2][1]})',
        'to_location': f'{stations[-1][0].strip()} ({stations[-1][1]})',
        'start_datetime': start.strftime('%Y-%m-%dT%H:%M'),
        'end_datetime': end.strftime('%Y-%m-%dT%H:%M'),
        'train_number': train.group(1), 'train_name': train.group(2).strip(),
        'pnr': pnr.group(), 'passengers': passengers,
    }
