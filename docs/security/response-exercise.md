# Private report tabletop exercise

Use this scenario only after the exercise owner approves the scope and
assigns a responder and a backup. Simulate all actions on paper. Keep the
record private. Do not send messages, change access or use live systems.

A fictional owner reports an unexpected model route change after losing a
phone. The session has since been revoked. A synthetic diagnostic event
contains only `model_route_changed` and a UTC timestamp.

1. **Receive.** Record a case ID, simulated receipt time in UTC, affected
   version and responder. Draft a private acknowledgment under the
   [reporting policy](../../SECURITY.md#reporting). Check it against the
   two-business-day target using the agreed working calendar.
2. **Assess and contain.** Treat the case as P1 for this exercise. Within
   24 hours of receipt, record the impact assessment and simulated containment.
   Account for re-enrollment, data already cached offline and settings that
   persist after [session revocation](../adr/0140-device-sessions.md).
   Include removal of network access, pausing affected connections, rotation
   of possibly exposed credentials and review of the saved route. Identify
   who could authorize each action. Escalate missed targets to the backup.
3. **Verify and close.** Describe how to verify that access stopped and the
   expected route was restored. Distinguish [local audit attribution](../adr/0159-settings-changes.md)
   from diagnostic evidence. Record unresolved questions and assign follow-up.
   Leave publication and any contact with reporters to a separate decision.

For each milestone record the simulated time, decision, owner, evidence
reference and outcome. Keep approval, actual exercise date, missed targets,
follow-up dates and reviewer sign-off with the record. A tabletop exercise
cannot verify delivery to a private inbox.
