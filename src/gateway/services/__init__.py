"""Domain services shared by HTTP routers, the worker and background loops.

Transaction ownership convention:

* ``services.*`` functions that take no ``session`` argument own their unit of
  work (``async with db.Session.begin()``), commit before returning DTOs and are
  safe to call from a router or a worker step.
* Functions that accept ``session`` operate on the caller's transaction. They
  never commit; the caller decides when the unit of work ends. These helpers are
  the building blocks for services that need to combine several writes.

Keeping the two styles visually distinct (a ``session`` parameter) prevents
nested/partial commits and makes it obvious where retries and ``IntegrityError``
handling belong.
"""
