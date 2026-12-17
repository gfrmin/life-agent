"""life_agent.reach — the agent's outward channels.

Transport + persona only. The GTD *truth* and *logic* live in ``life_agent.tasks`` (the
event ledger + the command layer); ``reach`` just carries messages and speaks in the
agent's voice. ``telegram`` is the dumb pipe (send); ``inbox`` hands a tell to the owner's
inbox; ``digest`` is the daily summary; ``web`` is the task board.
"""
