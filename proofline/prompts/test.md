Write an automated test for this task BEFORE the code exists. It must fail now and pass once the task is done.

TASK: $task
STEPS: $steps
REQUIREMENT $req_id: $req_text
ACCEPTANCE CRITERIA:
$acceptance

TEST FRAMEWORK: $framework
WRITE THE TEST IN: $test_file
$test_file_state
EXAMPLE OF AN EXISTING TEST IN THIS REPO (copy its imports and style):
$example

RELEVANT SOURCE FILES:
$sources
$feedback
Rules:
- Test only the behaviour in the acceptance criteria, through the names described in STEPS.
- Do not change source files. No skip/only markers. No network calls. Keep it short: 1 to 4 test cases.
$edit_format
