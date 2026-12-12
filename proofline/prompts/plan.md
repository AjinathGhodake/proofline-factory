Plan the work to implement these requirements in the existing codebase.

REQUIREMENTS:
$requirements
$extra
CODEBASE MAP (path: symbols):
$map

TESTS: framework = $framework. Existing test files: $test_examples

Rules:
- Each task delivers ONE behaviour of one requirement and changes 1 to 3 source files.
- "files" must be paths that exist in the map. Files to create go in "new_files".
- "test_file" is where the task's automated test goes: an existing test file, or a new one next to similar tests.
- "steps": 1-3 short, concrete sentences naming the functions/classes/endpoints to add or change.
- Order tasks so a task only depends on earlier ones ("depends_on" lists earlier task numbers). At most $max_tasks tasks.

Reply with ONLY this JSON, nothing else:
{"tasks":[{"title":"...","requirements":["R1"],"files":["path"],"new_files":[],"test_file":"path","steps":"...","depends_on":[]}]}
