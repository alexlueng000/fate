-- MySQL 8, fate_stage only. Back up before running. ALTER TABLE commits implicitly.
-- Preserve every existing ENUM ordinal. Do not guess unfamiliar column definitions.
SET @kind_sql = NULL;
SELECT CASE
  WHEN DATA_TYPE = 'varchar' AND CHARACTER_MAXIMUM_LENGTH >= 12
    THEN 'SELECT ''READY: varchar'' AS kind_check'
  WHEN DATA_TYPE = 'enum'
    AND LOCATE('''consultation''', BINARY COLUMN_TYPE) > 0
    AND LOCATE('''report''', BINARY COLUMN_TYPE) > 0
    THEN 'SELECT ''READY: enum'' AS kind_check'
  WHEN DATA_TYPE = 'enum' AND EXTRA = ''
    AND FIND_IN_SET('NO_BACKSLASH_ESCAPES', @@SESSION.sql_mode) = 0
    AND COLUMN_TYPE REGEXP '^enum[(]''[A-Za-z0-9_-]+''(,''[A-Za-z0-9_-]+'')*[)]$'
    AND (COLUMN_DEFAULT IS NULL OR COLUMN_DEFAULT REGEXP '^[A-Za-z0-9_-]+$')
    THEN CONCAT(
      'ALTER TABLE `fate_stage`.`products` MODIFY COLUMN `kind` ',
      LEFT(COLUMN_TYPE, CHAR_LENGTH(COLUMN_TYPE) - 1),
      IF(LOCATE('''consultation''', BINARY COLUMN_TYPE) = 0, ',''consultation''', ''),
      IF(LOCATE('''report''', BINARY COLUMN_TYPE) = 0, ',''report''', ''),
      ') CHARACTER SET ', CHARACTER_SET_NAME, ' COLLATE ', COLLATION_NAME,
      IF(IS_NULLABLE = 'YES', ' NULL', ' NOT NULL'),
      IF(COLUMN_DEFAULT IS NULL, '', CONCAT(' DEFAULT ', QUOTE(COLUMN_DEFAULT))),
      ' COMMENT ', QUOTE(COLUMN_COMMENT), ', ALGORITHM=INPLACE')
  ELSE 'SELECT ''STOP: inspect SHOW CREATE TABLE products'' AS kind_check'
END INTO @kind_sql
FROM information_schema.COLUMNS
WHERE DATABASE() = 'fate_stage' AND TABLE_SCHEMA = 'fate_stage'
  AND TABLE_NAME = 'products' AND COLUMN_NAME = 'kind';
SET @kind_sql = COALESCE(@kind_sql, 'SELECT ''STOP: check database and products.kind'' AS kind_check');
SELECT @kind_sql AS planned_sql;
PREPARE stage_kind_stmt FROM @kind_sql;
EXECUTE stage_kind_stmt;
DEALLOCATE PREPARE stage_kind_stmt;
SHOW FULL COLUMNS FROM products LIKE 'kind';
