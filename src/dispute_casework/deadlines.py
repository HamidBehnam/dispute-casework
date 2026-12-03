"""Regulation E error-resolution time limits (12 CFR 1005.11) on the bank's calendar.

Each period counts from its trigger day, which is day 0; its last day is the
deadline. Business days are the committed calendar's, so for a trigger on a
closed day, business day 1 is the next business day. Calendar-day periods are not
moved off a weekend or holiday. A notice received before the statement that first
reflects the error is sent is timely. Every row names the paragraph of the pinned
corpus that sets it.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

import holidays
from pydantic import BaseModel, ConfigDict

from dispute_casework.calendar_build import CALENDAR


class BankCalendar(BaseModel):
    model_config = ConfigDict(strict=True)

    first_day: date
    last_day: date
    closed_weekdays: dict[date, str]


BANK_CALENDAR = BankCalendar.model_validate_json(CALENDAR.read_bytes())
CLOSED_DAYS = holidays.HolidayBase(expand=False)
CLOSED_DAYS.update(list(BANK_CALENDAR.closed_weekdays))
FIRST_DAY, LAST_DAY = BANK_CALENDAR.first_day, BANK_CALENDAR.last_day


# The bank's closed days are known only from FIRST_DAY to LAST_DAY, and holidays counts
# outside that range as if no weekday were closed: no business-day count starts outside
# it and no returned date falls outside it.
def outside_calendar(day: date) -> ValueError:
    return ValueError(f"{day} is outside the bank calendar, {FIRST_DAY} to {LAST_DAY}")


@dataclass(frozen=True)
class Deadline:
    duty: Literal[
        "notice_of_error",
        "written_confirmation",
        "determine_error",
        "provisional_credit",
        "complete_investigation",
        "inform_of_provisional_credit",
        "report_results",
        "correct_error",
    ]
    due_on: date
    paragraph_id: str


@dataclass(frozen=True)
class Deadlines:
    notice_timely: bool
    deadlines: tuple[Deadline, ...]


def compute_deadlines(
    *,
    statement_sent_on: date | None,
    notice_received_on: date,
    transfer_on: date,
    first_deposit_on: date | None,
    initiated_in_state: bool,
    pos_debit_card: bool,
    written_confirmation_required: bool,
    provisionally_credited_on: date | None = None,
    investigation_completed_on: date | None = None,
    error_found_on: date | None = None,
) -> Deadlines:
    later_dates = [
        day
        for day in (
            provisionally_credited_on,
            investigation_completed_on,
            error_found_on,
        )
        if day is not None
    ]
    for day in later_dates:
        if day < notice_received_on:
            raise ValueError(
                f"{day} is before the notice of error, received {notice_received_on}"
            )

    rows: list[Deadline] = []
    notice_timely = True
    if statement_sent_on is not None:
        if statement_sent_on > LAST_DAY:
            raise outside_calendar(statement_sent_on)
        last_timely_day = statement_sent_on + timedelta(days=60)
        notice_timely = notice_received_on <= last_timely_day
        rows.append(
            Deadline(
                "notice_of_error",
                last_timely_day,
                "1005.11(b)(1)(i)" if notice_timely else "1005.11(b)(1)-7",
            )
        )

    if notice_timely:
        for day in [notice_received_on, *later_dates]:
            if not FIRST_DAY <= day <= LAST_DAY:
                raise outside_calendar(day)
        new_account = (
            first_deposit_on is not None
            and 0 <= (transfer_on - first_deposit_on).days <= 30
        )
        if written_confirmation_required:
            rows.append(
                Deadline(
                    "written_confirmation",
                    CLOSED_DAYS.get_nth_working_day(notice_received_on, 10),
                    "1005.11(b)(2)",
                )
            )
        if new_account:
            determine_by = CLOSED_DAYS.get_nth_working_day(notice_received_on, 20)
            rows.append(Deadline("determine_error", determine_by, "1005.11(c)(3)(i)"))
            rows.append(
                Deadline("provisional_credit", determine_by, "1005.11(c)(3)(i)")
            )
        else:
            determine_by = CLOSED_DAYS.get_nth_working_day(notice_received_on, 10)
            rows.append(Deadline("determine_error", determine_by, "1005.11(c)(1)"))
            rows.append(
                Deadline("provisional_credit", determine_by, "1005.11(c)(2)(i)")
            )
        if new_account or not initiated_in_state or pos_debit_card:
            rows.append(
                Deadline(
                    "complete_investigation",
                    notice_received_on + timedelta(days=90),
                    "1005.11(c)(3)(ii)",
                )
            )
        else:
            rows.append(
                Deadline(
                    "complete_investigation",
                    notice_received_on + timedelta(days=45),
                    "1005.11(c)(2)",
                )
            )
        if provisionally_credited_on is not None:
            rows.append(
                Deadline(
                    "inform_of_provisional_credit",
                    CLOSED_DAYS.get_nth_working_day(provisionally_credited_on, 2),
                    "1005.11(c)(2)(ii)",
                )
            )
        if investigation_completed_on is not None:
            rows.append(
                Deadline(
                    "report_results",
                    CLOSED_DAYS.get_nth_working_day(investigation_completed_on, 3),
                    "1005.11(c)(1)"
                    if investigation_completed_on <= determine_by
                    else "1005.11(c)(2)(iv)",
                )
            )
        if error_found_on is not None:
            rows.append(
                Deadline(
                    "correct_error",
                    CLOSED_DAYS.get_nth_working_day(error_found_on, 1),
                    "1005.11(c)(1)"
                    if error_found_on <= determine_by
                    else "1005.11(c)(2)(iii)",
                )
            )

    for row in rows:
        if not FIRST_DAY <= row.due_on <= LAST_DAY:
            raise outside_calendar(row.due_on)
    return Deadlines(notice_timely, tuple(rows))
