"""What keeps an outage of Gmail, Google Calendar or the model API from doing harm
(docs/resilience.md).

- ``retries``: Temporal repeats each failed activity with exponential backoff;
- ``circuit``: a circuit breaker per dependency stops a down service from being hammered. Its
  rules are in ``rules``, which the dashboard reads too; its state is in ``store.breakers``, so
  that every worker shares it;
- ``guarded``: the ports behind their breakers;
- ``failover``: a second model answers when the first one cannot.

``assistant.wiring`` builds the breakers and the model client from the settings.
"""
