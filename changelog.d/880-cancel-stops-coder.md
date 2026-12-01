Operator cancellation now waits up to five seconds for the running drive to finish,
including coder subprocess teardown, before reporting `drive_cancelled: true`.
If stopping cannot be confirmed, the reply includes `drive_stopped: false` and a
short `drive_detail`; cancelling a card with no live drive keeps its existing reply.
Repeated cancellation waits for cleanup already in progress without interrupting it.
