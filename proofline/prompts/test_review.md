An acceptance test was written for this task before the code. The code was then written, but part of the test still fails.
Decide whether the TEST itself is wrong.

REQUIREMENT $req_id: $req_text
ACCEPTANCE CRITERIA:
$acceptance

THE ACCEPTANCE TEST:
$test

THE CODE CHANGE SO FAR (diff):
$diff

TEST OUTPUT:
$test_output

The test is wrong only if it contradicts the requirement or itself. For example: two cases expect opposite results for the same call,
a case expects an error for valid input, or a case checks a detail the requirement does not ask for.
If the code is wrong and the test is right, reply with exactly one line: KEEP

If the test is wrong, reply with:
REASON: one sentence saying which case is wrong and why
then the corrected test file as one FILE: block. Keep every case that matches the requirement. Fix or remove only the wrong ones.
Do not weaken correct cases. No skip markers. The test must still fail on the code from before this task.

FILE: $test_file
```
the complete corrected test file
```
