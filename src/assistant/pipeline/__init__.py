"""The decision pipeline: one parsed email in, what should happen out.

The workflow activities and the offline eval runner call the same functions, so the eval
measures the logic that runs in production. Everything that leaves the system is built here, so
code in one place decides recipients and headers. In reading order:

- ``decisions``: what to do, with the two model calls and the slot search
- ``reasons``: the phrases that say why something was held back
- ``outgoing``: every mail
- ``approval_request``: what the manager is asked to approve
- ``audit``: the record of what was decided and done
- ``trim``: the bounded copy of the email in workflow history
- ``checks``: the refusal of a time without a zone
"""
