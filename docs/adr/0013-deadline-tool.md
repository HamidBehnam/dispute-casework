# ADR 0013: The Regulation E deadline tool

Status: Accepted.

## Context

A case's time limits under 12 CFR 1005.11 decide what the bank owes the customer and by when: whether the notice of error was timely, when the bank must determine whether an error occurred, credit the account provisionally, finish its investigation, report and correct. The design makes this arithmetic deterministic code exposed as a tool, never the model's, and has every row cite the paragraph that sets it, so the agent's citation check and the deadline panel can resolve it. Business days under 1005.2(d) are the institution's own, and the bank's are the committed two-year calendar (ADR 0010).

## Decision

- **One plain function, `compute_deadlines` in `dispute_casework.deadlines`, the design's seam.**
  - It takes the regulation's facts, not bank records, as keyword arguments: the dates `statement_sent_on` (None while the statement first reflecting the error has not been sent), `notice_received_on`, `transfer_on` and `first_deposit_on` (None when there is none), and three flags, `initiated_in_state`, `pos_debit_card` and `written_confirmation_required`. Three later-known dates are optional: `provisionally_credited_on`, `investigation_completed_on` and `error_found_on`. Mapping the bank's fields to these facts belongs to the caller.
  - It returns `Deadlines`: `notice_timely` and a tuple of `Deadline` rows, each a `duty`, a `due_on` date and the `paragraph_id` of the pinned Part 1005 corpus that sets it. Both are frozen dataclasses.
  - The function reads no clock; every date is an argument.
- **The periods, in the order the rows are returned.**
  - `notice_of_error`, only when `statement_sent_on` is given: 60 days after the statement is sent, citing 1005.11(b)(1)(i). A notice received after that day is late: the row cites comment 1005.11(b)(1)-7, which releases the institution from the section for that notice, `notice_timely` is false, and it is the only row. Without a statement the notice is timely and there is no such row; a notice received before the statement is sent is timely.
  - `written_confirmation`, only when the bank requires written confirmation of an oral notice: 10 business days after the notice, citing 1005.11(b)(2).
  - `determine_error` and `provisional_credit`: 10 business days after the notice, citing 1005.11(c)(1) and 1005.11(c)(2)(i). For a new account, one whose transfer is 0 to 30 days after the first deposit, both are 20 business days and cite 1005.11(c)(3)(i).
  - `complete_investigation`: 45 days after the notice, citing 1005.11(c)(2); 90 days, citing 1005.11(c)(3)(ii), for a new account, a transfer not initiated within a state, or a point-of-sale debit card transaction.
  - `inform_of_provisional_credit`, when the credit date is given: 2 business days after it, citing 1005.11(c)(2)(ii).
  - `report_results`, when the completion date is given: 3 business days after it, citing 1005.11(c)(1) when the investigation was completed on or before the `determine_error` date, and 1005.11(c)(2)(iv) after it.
  - `correct_error`, when the date the error was found is given: 1 business day after it, citing 1005.11(c)(1) on or before the `determine_error` date, and 1005.11(c)(2)(iii) after it.
- **The counting conventions.** Each period counts from its trigger day, which is day 0, and its last day is the deadline. The text counts forward from the event ("within 10 business days of receiving a notice"), comment 1005.2(d)-1 makes a notice effective even outside normal business hours, and comment 1005.11(c)-5 names "the 10-business-day or 45-calendar-day time limits". Business days are counted after the trigger day, so for a notice received on a closed day business day 1 is the next business day, and an open trigger day is not counted. Calendar-day periods (the 60-day window and the 45- and 90-day periods) end on their last day even on a weekend or a closed weekday. Written confirmation stays 10 business days when 1005.11(c)(3)(i) extends the determination to 20, since that paragraph extends only paragraphs (c)(1) and (2).
- **The days come from the committed calendar.**
  - At import, a pydantic model with `strict=True` reads `first_day`, `last_day` and `closed_weekdays` from `src/dispute_casework/calendar/bank-2026-2027.json`; a missing field, a wrong type or an impossible date fails the import naming the field.
  - The closed weekdays fill a bare `holidays.HolidayBase(expand=False)`, and holidays' `get_nth_working_day` counts business days over those days and its Saturday and Sunday weekend. No holidays market is queried at run time. ADR 0010 says the tool "will read its business days from the committed file, not from a library call at run time": the tool's business days are the file's, and the library is called at run time only to count over them.
  - Calendar-day periods are `date + timedelta`.
- **Two refusals, each one `ValueError` with the project's own sentence, raised before any row is returned.**
  - The order check runs first: a later-known date before the notice is refused, naming both dates ("2026-06-12 is before the notice of error, received 2026-06-15"), whether or not the notice is timely; the same day is accepted. A call that meets both refusals is refused for the order.
  - The range checks follow, in this order, each naming the refused date and the range ("2028-01-04 is outside the bank calendar, 2026-01-01 to 2027-12-31"):
    - a statement sent after the calendar's last day, before its 60 days are added, since its 60th day cannot be in range;
    - for a timely notice, the notice and then each later-known date, the dates a business-day count starts from, before anything is counted from them;
    - each returned date, in row order.
  - Not checked: `transfer_on` and `first_deposit_on`, which are only compared; a statement sent before the first day, whose 60th day is checked as a returned date; and the notice and later-known dates of a late notice, from which nothing is counted. The new-account test takes the number of days between two dates, so it raises nothing for any two dates. ADR 0010 left dates outside 2026–2027 to this step: the tool refuses those the calendar governs.
  - A call returns all its rows or none, and for any `date` arguments, `datetime` excepted, it returns its rows or raises one of these two refusals; no other exception leaves the function.
- **The window stays 2026–2027,** the committed calendar's.
- **The oracle.** `tests/deadline_oracle.json` holds 70 cases, 47 with their expected rows and 23 refusals. Every expected value was counted by hand against the calendar's closed weekdays, never by running code; no expected value comes from the tool or from code that shares its logic. Each expected value was also counted a second time from the case's arguments, by a reader who had not seen the expected values, and all 70 cases agreed. The cases cover the seed's dispute scenarios, notices on closed days, the Fridays before Saturday holidays, counts across holidays and year ends, the new-account bounds, the calendar's first and last days, and dates at the edge of `date.max`. A test checks that every paragraph ID the accepted cases cite is a paragraph of the pinned corpus.

## What it does

Given a notice's facts, the tool returns each Regulation E time limit of 1005.11 in scope with its date on the bank's calendar and the paragraph that sets it, or refuses the whole call with one sentence naming the date at fault. The same arguments give the same rows on every run.

## What it changed and what it costs

**What it changed.** The project gains one module, `dispute_casework.deadlines`, and its oracle. No dependency, table, migration, route or MCP tool is added: holidays and pydantic were already runtime dependencies, and step 12 exposes the function as the MCP tool.

**What it costs:**
- **The window ends on 2027-12-31.** A timely notice received after 2027-11-16 is refused on every path, after 2027-10-02 on the 90-day path, and a statement must be sent by 2027-11-01. A statement sent on or before 2025-11-01 puts its 60th day before the first day, so that call is refused even when the notice is late. Extending the window means a regenerated calendar.
- **The rows are not marked as alternatives.** `determine_error` under 1005.11(c)(1) and `provisional_credit` and `complete_investigation` under 1005.11(c)(2), or their (c)(3) extensions, are returned together; which path the bank takes is not modelled.
- **The credit's conditions are not modelled.** 1005.11(c)(2)(i)(A), which lets the bank withhold the credit when a required written confirmation does not arrive in time, is permissive and the approver's to apply; (B), on accounts subject to Regulation T, fits no account the bank holds. Both are left to steps 12 and 16.
- **1005.11(b)(3) waits for step 21,** which adds the documentation request it follows; until then `notice_timely` is computed from the statement alone.
- **Argument types are not validated** in the function: a `datetime`, which is a `date`, raises `TypeError` where it is compared with or subtracted from a `date`. The MCP boundary validates the arguments from the type hints at step 12.
- **`duty` also names the consumer's two limits,** the notice window and the written confirmation, beside the bank's duties.
- **Whether a new account is excluded** because the customer held another account at the bank for 30 days is the caller's to decide; the caller then passes no `first_deposit_on`. The (c)(3) periods apply because the bank discloses them, as comment 1005.7(b)(10)-2 requires; that comment takes new accounts "as defined in Regulation CC".

## Why it over the alternatives

- **The project's own rule content over a vendor's.** Open-source code and hosted dispute platforms compute or track some 1005.11 time limits, and none read returns every limit in scope with its pinned paragraph ID on the committed bank calendar, offline.
- **holidays' `get_nth_working_day` over numpy's `busday_offset` or bizdays.** Its counting is the convention above with nothing to choose, and holidays is already pinned exactly for the calendar. numpy refuses a closed start day by default, counts one business day late after it with `roll="forward"`, and matches the convention only with `roll="backward"`, a mode the code would have to choose. bizdays is a new dependency that brings pandas.
- **A plain comparison for the range refusal over a pydantic bound,** decided on Dec 2, 2026. A titled pydantic `TypeAdapter` refused the same calls among the cases checked, but it names the range only through a title pydantic documents for the JSON schema; that the title heads the error is observed, not documented. Pydantic's bounds without the title name one bound, not the range, and an `AfterValidator` would hold the same comparison.
- **Every returned date inside the window over refusing business-day counts only.** The step's design is a tool that refuses a date outside the calendar's range, so the whole call is refused when a date the calendar governs is outside it; the cost is the window's two ends above.
- **The facts as arguments over the bank's fields.** The oracle then tests the regulation's rule, not the mock bank's schema, and the golden set labels the arguments by hand.
- **Frozen dataclasses over pydantic models for the result.** The result is computed, not parsed, and the MCP boundary validates the arguments.
- **The lengths where they are used over a decision table.** Eight rows with eight lengths read as the rule where it is applied, and the tests are the table.
