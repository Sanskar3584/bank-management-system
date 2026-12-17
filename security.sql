-- security.sql: run once, after schema.sql (on a new database, or on one that already
-- has data: existing transactions are hashed into chains as part of the upgrade).
--   mysql -u root -p bankdb < schema.sql
--   mysql -u root -p bankdb < security.sql
--
-- 1. Room for Argon2id hashes (~97 chars). Legacy SHA-256 hex hashes still fit and
--    are upgraded to Argon2id the next time the customer signs in (see api/main.py).
-- 2. A tamper-evident ledger. Every transaction stores the SHA-256 hash of the
--    account's previous transaction (prev_hash) and of itself (row_hash), so editing,
--    deleting or reordering any row breaks the chain from that row on. The hash covers
--    every column except txn_id, with narration last so a '|' in it can't shift fields.
--    ledger_tools.py re-checks the chains and signs the chain heads with Ed25519.
-- 3. One row per account in ledger_heads holds the hash of its newest transaction.
--    The chain trigger locks that row, so writers to the same account queue up and
--    two of them can never link to the same predecessor, at any isolation level.
-- 4. Signed ledger digests: the chain heads of every account at a point in time,
--    signed with an Ed25519 key that never enters the database.

ALTER TABLE customers MODIFY password_hash VARCHAR(255) DEFAULT NULL;

ALTER TABLE transactions
  ADD COLUMN prev_hash CHAR(64) DEFAULT NULL,
  ADD COLUMN row_hash  CHAR(64) DEFAULT NULL,
  ADD KEY idx_txn_chain (account_id, txn_id);

CREATE TABLE ledger_heads (
  account_id BIGINT   NOT NULL PRIMARY KEY,
  head       CHAR(64) DEFAULT NULL,   -- row_hash of the newest transaction; NULL = none yet
  CONSTRAINT fk_ledger_head_account FOREIGN KEY (account_id)
    REFERENCES accounts (account_id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- Hash the transactions that are already there, oldest first, account by account.
-- The ledger is append-only, so the UPDATE trigger is lifted for the upgrade and
-- put back straight after.
DROP TRIGGER trg_block_ledger_update;

DELIMITER $$
CREATE PROCEDURE ledger_backfill()
BEGIN
  DECLARE v_done    INT DEFAULT 0;
  DECLARE v_id      BIGINT;
  DECLARE v_acc     BIGINT;
  DECLARE v_fields  TEXT;
  DECLARE v_acc_now BIGINT DEFAULT NULL;
  DECLARE v_prev    CHAR(64) DEFAULT NULL;
  DECLARE v_hash    CHAR(64);
  -- the same fields, in the same order, as trg_chain_ledger below
  DECLARE c CURSOR FOR
    SELECT txn_id, account_id,
           CONCAT_WS('|', account_id, txn_type, amount, balance_after, COALESCE(transfer_group, ''),
                     flagged, UNIX_TIMESTAMP(created_at), COALESCE(narration, ''))
      FROM transactions ORDER BY account_id, txn_id;
  DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1;
  OPEN c;
  each_row: LOOP
    FETCH c INTO v_id, v_acc, v_fields;
    IF v_done THEN LEAVE each_row; END IF;
    IF v_acc_now IS NULL OR v_acc <> v_acc_now THEN
      SET v_acc_now = v_acc, v_prev = NULL;
    END IF;
    SET v_hash = SHA2(CONCAT(COALESCE(v_prev, 'GENESIS'), '|', v_fields), 256);
    UPDATE transactions SET prev_hash = v_prev, row_hash = v_hash WHERE txn_id = v_id;
    SET v_prev = v_hash;
  END LOOP;
  CLOSE c;
END$$
DELIMITER ;

START TRANSACTION;
CALL ledger_backfill();
INSERT INTO ledger_heads (account_id, head)
SELECT a.account_id,
       (SELECT t.row_hash FROM transactions t
         WHERE t.account_id = a.account_id ORDER BY t.txn_id DESC LIMIT 1)
  FROM accounts a;
COMMIT;
DROP PROCEDURE ledger_backfill;

DELIMITER $$
CREATE TRIGGER trg_block_ledger_update BEFORE UPDATE ON transactions FOR EACH ROW
BEGIN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Ledger is immutable: UPDATE forbidden';
END$$

CREATE TRIGGER trg_ledger_head_for_new_account AFTER INSERT ON accounts FOR EACH ROW
BEGIN
  INSERT INTO ledger_heads (account_id, head) VALUES (NEW.account_id, NULL);
END$$

CREATE TRIGGER trg_chain_ledger BEFORE INSERT ON transactions
FOR EACH ROW FOLLOWS trg_flag_large_txn
BEGIN
  DECLARE v_found INT DEFAULT 0;
  DECLARE v_prev  CHAR(64) DEFAULT NULL;
  -- Lock the account's chain head. A second writer to the same account waits here
  -- until the first commits, then reads the head the first one left, so the chain
  -- can't fork whatever the isolation level. The procedures already hold the
  -- account row lock, so for them this lock is never contended.
  SELECT 1, head INTO v_found, v_prev
    FROM ledger_heads WHERE account_id = NEW.account_id FOR UPDATE;
  IF v_found = 0 THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Ledger chain head missing for this account';
  END IF;
  SET NEW.created_at = COALESCE(NEW.created_at, CURRENT_TIMESTAMP(3));
  SET NEW.prev_hash = v_prev;
  SET NEW.row_hash = SHA2(CONCAT_WS('|',
        COALESCE(v_prev, 'GENESIS'), NEW.account_id, NEW.txn_type, NEW.amount,
        NEW.balance_after, COALESCE(NEW.transfer_group, ''), NEW.flagged,
        UNIX_TIMESTAMP(NEW.created_at), COALESCE(NEW.narration, '')), 256);
  UPDATE ledger_heads SET head = NEW.row_hash WHERE account_id = NEW.account_id;
END$$
DELIMITER ;

CREATE TABLE ledger_digests (
  digest_id         BIGINT      NOT NULL AUTO_INCREMENT PRIMARY KEY,
  created_at        TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  account_count     INT         NOT NULL,
  message_sha256    CHAR(64)    NOT NULL,   -- SHA-256 of the signed message
  signature         CHAR(128)   NOT NULL,   -- Ed25519 signature, hex
  public_key_sha256 CHAR(64)    NOT NULL    -- which key signed it
) ENGINE=InnoDB;

CREATE TABLE ledger_digest_heads (
  digest_id   BIGINT   NOT NULL,
  account_id  BIGINT   NOT NULL,
  last_txn_id BIGINT   NOT NULL,
  head        CHAR(64) NOT NULL,
  PRIMARY KEY (digest_id, account_id),
  CONSTRAINT fk_head_digest FOREIGN KEY (digest_id) REFERENCES ledger_digests (digest_id)
) ENGINE=InnoDB;
