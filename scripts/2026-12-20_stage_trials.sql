-- MySQL 8, fate_stage only. Back up before running. ALTER TABLE commits implicitly.
-- Preserve every existing ENUM ordinal. Do not guess unfamiliar column definitions.
SET @trial_sql = NULL;
SELECT CASE
  WHEN DATA_TYPE = 'varchar' AND CHARACTER_MAXIMUM_LENGTH >= 7
    THEN 'SELECT ''READY: varchar'' AS trial_check'
  WHEN DATA_TYPE = 'enum'
    AND LOCATE('''PREVIEW''', BINARY COLUMN_TYPE) > 0
    THEN 'SELECT ''READY: enum'' AS trial_check'
  WHEN DATA_TYPE = 'enum' AND EXTRA = ''
    AND FIND_IN_SET('NO_BACKSLASH_ESCAPES', @@SESSION.sql_mode) = 0
    AND COLUMN_TYPE REGEXP '^enum[(]''[A-Za-z0-9_-]+''(,''[A-Za-z0-9_-]+'')*[)]$'
    AND (COLUMN_DEFAULT IS NULL OR COLUMN_DEFAULT REGEXP '^[A-Za-z0-9_-]+$')
    THEN CONCAT(
      'ALTER TABLE `fate_stage`.`orders` MODIFY COLUMN `status` ',
      LEFT(COLUMN_TYPE, CHAR_LENGTH(COLUMN_TYPE) - 1),
      IF(LOCATE('''PREVIEW''', BINARY COLUMN_TYPE) = 0, ',''PREVIEW''', ''),
      ') CHARACTER SET ', CHARACTER_SET_NAME, ' COLLATE ', COLLATION_NAME,
      IF(IS_NULLABLE = 'YES', ' NULL', ' NOT NULL'),
      IF(COLUMN_DEFAULT IS NULL, '', CONCAT(' DEFAULT ', QUOTE(COLUMN_DEFAULT))),
      ' COMMENT ', QUOTE(COLUMN_COMMENT), ', ALGORITHM=INPLACE')
  ELSE 'SELECT ''STOP: inspect SHOW CREATE TABLE orders'' AS trial_check'
END INTO @trial_sql
FROM information_schema.COLUMNS
WHERE DATABASE() = 'fate_stage' AND TABLE_SCHEMA = 'fate_stage'
  AND TABLE_NAME = 'orders' AND COLUMN_NAME = 'status';
SET @trial_sql = COALESCE(@trial_sql, 'SELECT ''STOP: check database and orders.status'' AS trial_check');
SELECT @trial_sql AS planned_sql;
PREPARE stage_status_stmt FROM @trial_sql;
EXECUTE stage_status_stmt;
DEALLOCATE PREPARE stage_status_stmt;
SHOW FULL COLUMNS FROM orders LIKE 'status';
