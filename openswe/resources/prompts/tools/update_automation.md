Update an automation you created, or any automation as an admin, preserving omitted fields.
Pass ``enabled: false`` to pause it.
Set `icon` to a dashboard picker key like `icon:sparkle` or one emoji like `emoji:🚀`.
Pass `icon: null` to restore the default.
Only admins edit system automations, and pass ``system`` to make one personal or system.
A personal automation runs as its creator and is billed to them.
Set `model_id` and a supported `effort` to select a model.
Pass `model_id: "auto"` to clear the selection (Auto for personal automations, workspace default for system automations).

``triggers`` replaces every trigger, in the same shape ``create_automation`` takes; pass the full list, including triggers you are keeping.
An automation keeps at least one trigger.
Schedule triggers accept an IANA ``timezone`` such as ``America/New_York``, defaulting to UTC when omitted.
Preserve each existing trigger’s time zone when replacing triggers unless the user requests a change; use a region time zone for schedules that follow local daylight saving time.
