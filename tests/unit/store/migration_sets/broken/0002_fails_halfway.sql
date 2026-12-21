-- The first statement succeeds, the second fails: the whole file must roll back.
CREATE TABLE half_done (id integer);
SELECT no_such_column FROM gadgets;
