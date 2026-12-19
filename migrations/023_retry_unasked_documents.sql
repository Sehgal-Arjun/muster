-- Recorded as unreadable because the model was not running, and never retried.
DELETE FROM extraction_failures
WHERE reason LIKE '%urlopen error%' OR reason LIKE '%HTTP Error 404%';
