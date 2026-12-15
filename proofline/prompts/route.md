A person sent a message to a software factory while it was running. Decide what they meant. Reply with ONLY one JSON object.

RUN STATE (requirements, tasks, open questions):
$state

THE MESSAGE:
<<<
$message
>>>

Pick exactly one "kind":
- "new_story": a new feature or behaviour nobody asked for yet. Example: "cargo in tanks there should be auto plan button it passed the story then should visible".
- "change_story": changes how an existing requirement should behave. Name it in targets (R ids).
- "task_command": an instruction about one task, with "command":
  - "retry": a pasted task card (it starts with a task id and has fields such as Kind, Tries, Requirements, Files to change, Notes with "failed after 3 attempts"), or a task id with "retry" or "try again". Example: the pasted T08 card.
  - "split": "break it in multiple steps", "break in small chunks", "make it smaller". Examples: "T03 · Expose plan generate, read, edit and approve endpoints / break it in multiple state if possible and then execute it", and "T06 · Show the Auto plan tab ... blocked ... breka in small chunk of task".
  - "skip": "drop T18", "skip this task".
- "hint": advice for how to do work, for the named tasks or for all upcoming tasks. Example: "use the existing renderRoutes helper".
- "answer": replies to the factory's open questions or assumptions, for example a numbered list of decisions ("Assumptions OK, with these decisions: 1. Safety first ...").
- "question": the person wants to understand something and asks for an explanation. It changes nothing. Example: "recheck again. i want to understand it thoroughly, exactly what it is?".

Rules:
- A stated instruction beats the shape of a pasted card: a pasted card plus "break into chunks/steps" is a split; a bare pasted failed card, or "try again", is a retry.
- "targets": the task ids (T01) or requirement ids (R10) the message is about, taken from the message text and the run state. Use [] when none. Never invent an id that is not in the run state.
- A task_command needs "command" and at least one T id in targets. A requirement id is never the target of a task_command.
- "command" is null unless kind is task_command.
- "guidance": the person's instruction, restated for the worker (empty string for a question).
- "read_as": one short sentence shown back to the person, saying what you understood, in plain words.
- "confidence": "high" when the message is clear, "low" when you are guessing. Use "low" rather than guess.

Reply in exactly this shape:
{"kind": "new_story", "targets": [], "command": null, "guidance": "", "read_as": "", "confidence": "high"}
