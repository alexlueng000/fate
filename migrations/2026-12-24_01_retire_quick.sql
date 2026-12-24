-- MySQL 8. Run once per database. Preserve the original sale state for rollback.
CREATE TABLE IF NOT EXISTS reading_sale_history (
  product_code VARCHAR(64) PRIMARY KEY, was_active BOOLEAN NOT NULL, retired_at DATETIME NOT NULL
) ENGINE=InnoDB;
START TRANSACTION;
INSERT INTO reading_sale_history (product_code, was_active, retired_at)
SELECT code, active, UTC_TIMESTAMP() FROM products
WHERE code='READING_QUICK_V1' AND NOT EXISTS
 (SELECT 1 FROM reading_sale_history WHERE product_code='READING_QUICK_V1');
UPDATE products SET active=0 WHERE code='READING_QUICK_V1';
COMMIT;
-- Only to deliberately resume sales, after rolling back code:
-- UPDATE products SET active=(SELECT was_active FROM reading_sale_history WHERE product_code='READING_QUICK_V1')
-- WHERE code='READING_QUICK_V1' AND EXISTS (SELECT 1 FROM reading_sale_history WHERE product_code='READING_QUICK_V1');
