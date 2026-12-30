-- Synthetic data of regression.spec.ts, the same in any version of the application: two sessions a
-- day after the ones already configured (21:00 and 22:00) and six teachers who are the only ones
-- with duty in them, so that whatever else the database holds is never chosen.
INSERT INTO timeslots (weekday, period_number, start_time, end_time)
SELECT d.weekday, m.last + p.n, p.start_time, p.end_time
  FROM (VALUES ('Monday'), ('Tuesday'), ('Wednesday'), ('Thursday'), ('Friday')) d (weekday),
       (VALUES (1, TIME '21:00', TIME '21:55'), (2, TIME '22:00', TIME '22:55')) p (n, start_time, end_time),
       (SELECT coalesce(max(period_number), 0) AS last FROM timeslots) m
 ORDER BY p.n, array_position(ARRAY['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'], d.weekday);
INSERT INTO teachers (first_name, last_name, email, active, duty_weight) VALUES
  ('Ana', 'Regresión-A', 'regresion.a@example.test', true, 1),
  ('Bruno', 'Regresión-B', 'regresion.b@example.test', true, 1),
  ('Carla', 'Regresión-C', 'regresion.c@example.test', true, 1),
  ('Dora', 'Regresión-D', 'regresion.d@example.test', true, 1),
  ('Elio', 'Regresión-E', 'regresion.e@example.test', true, 1),
  ('Fran', 'Regresión-F', 'regresion.falla@example.test', true, 1);
INSERT INTO availability (teacher_id, timeslot_id, duty_type)
SELECT t.id, s.id, CASE t.first_name WHEN 'Dora' THEN 'SUPPORT' ELSE 'GUARD' END
  FROM teachers t, timeslots s
 WHERE t.email IN ('regresion.b@example.test', 'regresion.c@example.test', 'regresion.d@example.test')
   AND s.start_time >= TIME '21:00';
