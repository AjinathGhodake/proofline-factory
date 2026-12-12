A change request arrived while the work is in progress. Update the requirement list.

CURRENT REQUIREMENTS (version $version):
$requirements

CHANGE REQUEST:
$cr

For EVERY current requirement give a status: "unchanged", "modified" (with the new text and acceptance criteria) or "removed".
Add new requirements with new ids starting at R$next and status "added".
Keep ids stable. Acceptance criteria use "WHEN <situation> THEN <expected result>".

Reply with ONLY this JSON, nothing else:
{"requirements":[{"id":"R1","status":"unchanged","text":"...","acceptance":["WHEN ... THEN ..."]}],"summary":"one sentence"}
