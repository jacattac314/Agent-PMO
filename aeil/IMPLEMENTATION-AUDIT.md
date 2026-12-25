# Implementation audit — 2026-12-20
Tested in Linux cloud workspace, not the Mac Studio. OpenSCAD exported 21 actual pose STLs; a separate mesh reader checked 9 watertight components per pose and envelope margins. The baseline SHA manifest passed 12/12; the new evidence manifest passed 30/30. FFmpeg generated and decoded the 20-second MP4. The projection was corrected after visual inspection and all pose vertices fit the intended frame. Second invocation emitted zero bytes. Eight unit tests pass, including durable retry budget, manifest tampering, mesh rejection, notification dedup, launchd configuration, and local bare Git remote publication with idempotent re-push.
 
Component-only improvement: foam clearance lower bound 11.8 to 21.8 mm in simplified assumed geometry. Historical project gates 3/12 unchanged. No physical vehicle validation, full cabin model, structural certification or complete sequence. Mac launchd installation and authentication for private GitHub evidence checkout unverified; actual GitHub code commit is separate from the local Git push test. Next design needs new versioned adapter.
 
Evidence artifact SHA256:
- AEIL-model-y-evidence.zip: 9ca09e3edac423eb8458ffe31f58fb1f7964679324eb16373ca9e68393892eb2
- Model-Y-AEIL-V37.mp4: 78a4c12ccb45e8bef450f22e2b483a284a7566a79238344ed07e37cf58524bd3
 
Public repository contains only code and sanitized numerical/test evidence. Full CAD, video, requirements and run logs retained separately.
