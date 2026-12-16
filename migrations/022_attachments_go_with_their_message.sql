-- A message deleted in Gmail was hidden and its attachments were not.
UPDATE docs SET missing_since = (
    SELECT p.missing_since FROM attachments a JOIN docs p ON p.id = a.doc_id
    WHERE a.extracted_doc_id = docs.id AND p.missing_since IS NOT NULL
)
WHERE missing_since IS NULL AND id IN (
    SELECT a.extracted_doc_id FROM attachments a JOIN docs p ON p.id = a.doc_id
    WHERE p.missing_since IS NOT NULL AND a.extracted_doc_id IS NOT NULL
);
