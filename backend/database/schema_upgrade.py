"""Idempotent runtime database schema upgrades for CookMate."""

from __future__ import annotations

import logging
from typing import Any

from backend.database.connection import fetch_all, transaction
from backend.database.nutrition_repository import recalculate_recipe_nutrition
from backend.services.nutrition_service import convert_quantity_to_base

logger = logging.getLogger(__name__)

_CHATBOT_KNOWLEDGE_BASE_DDL = """
CREATE TABLE IF NOT EXISTS chatbot_knowledge_base (
  kb_id INT NOT NULL AUTO_INCREMENT,
  topic VARCHAR(120) NOT NULL DEFAULT 'general',
  category VARCHAR(120) NOT NULL DEFAULT 'cooking_tip',
  title VARCHAR(255) NOT NULL,
  keywords_text TEXT NOT NULL,
  content TEXT NOT NULL,
  substitution_json JSON NULL,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  priority INT NOT NULL DEFAULT 10,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (kb_id),
  UNIQUE KEY uq_chatbot_kb_title (title(191)),
  KEY ix_chatbot_kb_topic (topic, is_active, priority)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_CHATBOT_SYNONYMS_DDL = """
CREATE TABLE IF NOT EXISTS chatbot_synonyms (
  synonym_id INT NOT NULL AUTO_INCREMENT,
  canonical_term VARCHAR(150) NOT NULL,
  variant_term VARCHAR(150) NOT NULL,
  region VARCHAR(60) NOT NULL DEFAULT 'toan_quoc',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (synonym_id),
  UNIQUE KEY uq_chatbot_synonym_pair (canonical_term(90), variant_term(90)),
  KEY ix_chatbot_synonym_variant (variant_term(90))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_CHATBOT_LEARNED_QA_DDL = """
CREATE TABLE IF NOT EXISTS chatbot_learned_qa (
  qa_id INT NOT NULL AUTO_INCREMENT,
  normalized_question VARCHAR(255) NOT NULL,
  question_text TEXT NOT NULL,
  intent VARCHAR(80) NOT NULL DEFAULT 'cooking',
  answer_text MEDIUMTEXT NOT NULL,
  keywords_text TEXT NOT NULL,
  matched_recipe_ids VARCHAR(255) NULL DEFAULT NULL,
  model_used VARCHAR(120) NOT NULL DEFAULT '',
  quality_score DECIMAL(5,2) NOT NULL DEFAULT 0.70,
  usage_count INT NOT NULL DEFAULT 1,
  is_verified BOOLEAN NOT NULL DEFAULT FALSE,
  source_type ENUM('CURATED','AUTO_LEARNED','GEMINI_VERIFIED') NOT NULL DEFAULT 'AUTO_LEARNED',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (qa_id),
  UNIQUE KEY uq_chatbot_learned_question (normalized_question(191)),
  KEY ix_chatbot_learned_quality (is_verified, quality_score, usage_count)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_PASSWORD_RESET_OTPS_DDL = """
CREATE TABLE IF NOT EXISTS password_reset_otps (
  id INT NOT NULL AUTO_INCREMENT,
  user_id INT NOT NULL,
  otp_hash VARCHAR(255) NOT NULL,
  expires_at DATETIME NOT NULL,
  attempts INT NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  used_at DATETIME NULL DEFAULT NULL,
  PRIMARY KEY (id),
  KEY ix_password_reset_otps_user_created (user_id, created_at),
  CONSTRAINT fk_password_reset_otps_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_OTP_RATE_LIMITS_DDL = """
CREATE TABLE IF NOT EXISTS otp_rate_limits (
  scope ENUM('email', 'ip') NOT NULL,
  key_hash CHAR(64) NOT NULL,
  hit_count INT NOT NULL DEFAULT 1,
  window_started_at DATETIME NOT NULL,
  last_hit_at DATETIME NOT NULL,
  expires_at DATETIME NOT NULL,
  PRIMARY KEY (scope, key_hash),
  KEY ix_otp_rate_limits_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_RECIPE_RATINGS_DDL = """
CREATE TABLE IF NOT EXISTS recipe_ratings (
  rating_id INT NOT NULL AUTO_INCREMENT,
  recipe_id INT NOT NULL,
  user_id INT NOT NULL,
  rating TINYINT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (rating_id),
  UNIQUE KEY uq_recipe_ratings_recipe_user (recipe_id, user_id),
  KEY ix_recipe_ratings_recipe (recipe_id),
  KEY ix_recipe_ratings_user (user_id),
  CONSTRAINT fk_recipe_ratings_recipe FOREIGN KEY (recipe_id) REFERENCES recipes (recipe_id) ON DELETE CASCADE,
  CONSTRAINT fk_recipe_ratings_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
  CONSTRAINT chk_recipe_ratings_range CHECK (rating BETWEEN 1 AND 5)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

RECIPE_TRANSLATIONS_DDL = """
CREATE TABLE IF NOT EXISTS recipe_translations (
  id INT NOT NULL AUTO_INCREMENT,
  recipe_id INT NOT NULL,
  language_code VARCHAR(16) NOT NULL DEFAULT 'en',
  translated_name VARCHAR(255) NOT NULL DEFAULT '',
  normalized_name VARCHAR(255) NOT NULL DEFAULT '',
  is_primary TINYINT(1) NOT NULL DEFAULT 1,
  translation_source VARCHAR(64) NOT NULL DEFAULT 'manual',
  verification_status ENUM('Pending', 'Approved', 'Rejected', 'Inactive') NOT NULL DEFAULT 'Pending',
  rejection_reason VARCHAR(500) NULL DEFAULT NULL,
  error_message VARCHAR(500) NULL DEFAULT NULL,
  source_text_hash CHAR(64) NULL DEFAULT NULL,
  reviewed_by INT NULL DEFAULT NULL,
  reviewed_at DATETIME NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_recipe_trans_dedup (recipe_id, language_code, normalized_name(191)),
  KEY ix_recipe_trans_search (language_code, verification_status, normalized_name(191)),
  KEY ix_recipe_trans_recipe_status (recipe_id, verification_status),
  KEY ix_recipe_trans_status_created (verification_status, created_at),
  KEY ix_recipe_trans_reviewed (reviewed_at),
  CONSTRAINT fk_recipe_translations_recipe
    FOREIGN KEY (recipe_id) REFERENCES recipes (recipe_id) ON DELETE CASCADE,
  CONSTRAINT fk_recipe_translations_reviewer
    FOREIGN KEY (reviewed_by) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

RECIPE_EDITORIAL_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS recipe_editorial_queue (
  queue_id INT NOT NULL AUTO_INCREMENT,
  recipe_id INT NOT NULL,
  issue_type ENUM('VALID', 'CONFIRMED TEMPLATE', 'INCOMPLETE', 'INVALID', 'NEEDS EDITOR', 'INSUFFICIENT EVIDENCE')
    NOT NULL DEFAULT 'CONFIRMED TEMPLATE',
  queue_group VARCHAR(64) NOT NULL DEFAULT 'TEMPLATE_BOILERPLATE_75',
  priority ENUM('CRITICAL', 'HIGH', 'MEDIUM', 'LOW') NOT NULL DEFAULT 'MEDIUM',
  editorial_status ENUM(
    'NEEDS_REVIEW',
    'IN_REVIEW',
    'NEEDS_OWNER_CONFIRMATION',
    'READY_FOR_APPROVAL',
    'COMPLETED',
    'REJECTED'
  ) NOT NULL DEFAULT 'NEEDS_REVIEW',
  assigned_to INT NULL DEFAULT NULL,
  editorial_reason TEXT NOT NULL,
  source_reference VARCHAR(500) NOT NULL DEFAULT '',
  verified_source_json LONGTEXT NULL DEFAULT NULL,
  draft_payload_json LONGTEXT NULL DEFAULT NULL,
  requires_ingredient_confirmation TINYINT(1) NOT NULL DEFAULT 0,
  ingredient_confirmed TINYINT(1) NOT NULL DEFAULT 0,
  reviewed_by INT NULL DEFAULT NULL,
  reviewed_at DATETIME NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (queue_id),
  UNIQUE KEY uq_editorial_queue_recipe (recipe_id),
  KEY ix_editorial_status_priority (editorial_status, priority),
  KEY ix_editorial_group (queue_group),
  CONSTRAINT fk_editorial_queue_recipe
    FOREIGN KEY (recipe_id) REFERENCES recipes (recipe_id) ON DELETE CASCADE,
  CONSTRAINT fk_editorial_queue_assignee
    FOREIGN KEY (assigned_to) REFERENCES users (user_id) ON DELETE SET NULL,
  CONSTRAINT fk_editorial_queue_reviewer
    FOREIGN KEY (reviewed_by) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

RECIPE_EDITORIAL_REVISIONS_DDL = """
CREATE TABLE IF NOT EXISTS recipe_editorial_revisions (
  revision_id INT NOT NULL AUTO_INCREMENT,
  recipe_id INT NOT NULL,
  queue_id INT NULL DEFAULT NULL,
  action_type VARCHAR(64) NOT NULL DEFAULT 'EDITORIAL_APPLY',
  before_snapshot_json LONGTEXT NOT NULL,
  after_snapshot_json LONGTEXT NOT NULL,
  source_reference VARCHAR(500) NOT NULL DEFAULT '',
  editor_note TEXT NULL DEFAULT NULL,
  acted_by INT NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (revision_id),
  KEY ix_editorial_rev_recipe (recipe_id, created_at),
  CONSTRAINT fk_editorial_rev_recipe
    FOREIGN KEY (recipe_id) REFERENCES recipes (recipe_id) ON DELETE CASCADE,
  CONSTRAINT fk_editorial_rev_queue
    FOREIGN KEY (queue_id) REFERENCES recipe_editorial_queue (queue_id) ON DELETE SET NULL,
  CONSTRAINT fk_editorial_rev_actor
    FOREIGN KEY (acted_by) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

INGREDIENT_TRANSLATIONS_DDL = """
CREATE TABLE IF NOT EXISTS ingredient_translations (
  id INT NOT NULL AUTO_INCREMENT,
  ingredient_id INT NOT NULL,
  language_code VARCHAR(16) NOT NULL DEFAULT 'en',
  translated_name VARCHAR(255) NOT NULL DEFAULT '',
  normalized_name VARCHAR(255) NOT NULL DEFAULT '',
  is_primary TINYINT(1) NOT NULL DEFAULT 1,
  translation_source VARCHAR(64) NOT NULL DEFAULT 'manual',
  verification_status ENUM('Pending', 'Approved', 'Rejected', 'Inactive') NOT NULL DEFAULT 'Pending',
  rejection_reason VARCHAR(500) NULL DEFAULT NULL,
  error_message VARCHAR(500) NULL DEFAULT NULL,
  source_text_hash CHAR(64) NULL DEFAULT NULL,
  reviewed_by INT NULL DEFAULT NULL,
  reviewed_at DATETIME NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_ingredient_trans_dedup (ingredient_id, language_code, normalized_name(191)),
  KEY ix_ingredient_trans_search (language_code, verification_status, normalized_name(191)),
  KEY ix_ingredient_trans_ing_status (ingredient_id, verification_status),
  KEY ix_ingredient_trans_status_created (verification_status, created_at),
  KEY ix_ingredient_trans_reviewed (reviewed_at),
  CONSTRAINT fk_ingredient_translations_ingredient
    FOREIGN KEY (ingredient_id) REFERENCES ingredients (ingredient_id) ON DELETE CASCADE,
  CONSTRAINT fk_ingredient_translations_reviewer
    FOREIGN KEY (reviewed_by) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_NUTRITION_LOOKUP_LOG_DDL = """
CREATE TABLE IF NOT EXISTS nutrition_lookup_log (
  log_id BIGINT NOT NULL AUTO_INCREMENT,
  ingredient_id INT NULL DEFAULT NULL,
  query_text VARCHAR(255) NOT NULL,
  normalized_query VARCHAR(255) NOT NULL,
  provider VARCHAR(80) NOT NULL DEFAULT 'gemini_grounded',
  status ENUM('success','cache_hit','no_source','api_error','auth_error','rate_limited','timeout','invalid_json','offline') NOT NULL,
  http_status INT NULL DEFAULT NULL,
  error_code VARCHAR(80) NULL DEFAULT NULL,
  error_message VARCHAR(500) NULL DEFAULT NULL,
  source_name VARCHAR(255) NULL DEFAULT NULL,
  source_url VARCHAR(1000) NULL DEFAULT NULL,
  raw_payload_json LONGTEXT NULL DEFAULT NULL,
  duration_ms INT NOT NULL DEFAULT 0,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (log_id),
  KEY ix_nutrition_log_ingredient (ingredient_id, created_at),
  KEY ix_nutrition_log_query (normalized_query(191), created_at),
  KEY ix_nutrition_log_status (status, created_at),
  CONSTRAINT fk_nutrition_log_ingredient FOREIGN KEY (ingredient_id) REFERENCES ingredients (ingredient_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

_USER_NOTIFICATIONS_DDL = """
CREATE TABLE IF NOT EXISTS user_notifications (
  notification_id BIGINT NOT NULL AUTO_INCREMENT,
  user_id INT NOT NULL,
  recipe_id INT NULL DEFAULT NULL,
  ingredient_id INT NULL DEFAULT NULL,
  type VARCHAR(60) NOT NULL DEFAULT 'clarification_requested',
  title VARCHAR(255) NOT NULL,
  message TEXT NOT NULL,
  is_read TINYINT(1) NOT NULL DEFAULT 0,
  created_by INT NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (notification_id),
  KEY ix_notifications_user_read (user_id, is_read, created_at),
  CONSTRAINT fk_notifications_user FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
  CONSTRAINT fk_notifications_recipe FOREIGN KEY (recipe_id) REFERENCES recipes (recipe_id) ON DELETE CASCADE,
  CONSTRAINT fk_notifications_ingredient FOREIGN KEY (ingredient_id) REFERENCES ingredients (ingredient_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

COMMENT_MODERATION_LOGS_DDL = """
CREATE TABLE IF NOT EXISTS comment_moderation_logs (
  log_id BIGINT NOT NULL AUTO_INCREMENT,
  comment_id INT NULL DEFAULT NULL,
  comment_ref_id INT NOT NULL,
  recipe_id INT NULL DEFAULT NULL,
  actor_user_id INT NULL DEFAULT NULL,
  actor_role VARCHAR(32) NOT NULL DEFAULT 'system',
  action_type VARCHAR(48) NOT NULL,
  before_status VARCHAR(32) NULL DEFAULT NULL,
  after_status VARCHAR(32) NOT NULL,
  reason VARCHAR(500) NOT NULL DEFAULT '',
  metadata_json LONGTEXT NULL DEFAULT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (log_id),
  KEY ix_cml_comment_ref (comment_ref_id, created_at),
  KEY ix_cml_comment_created (comment_id, created_at),
  KEY ix_cml_actor (actor_user_id, created_at),
  KEY ix_cml_action (action_type, created_at),
  CONSTRAINT fk_cml_comment FOREIGN KEY (comment_id) REFERENCES comments (comment_id) ON DELETE SET NULL,
  CONSTRAINT fk_cml_actor FOREIGN KEY (actor_user_id) REFERENCES users (user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def _table_exists(table_name: str) -> bool:
    rows = fetch_all(
        "SELECT TABLE_NAME AS name FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return bool(rows)


def _existing_columns(table_name: str) -> dict[str, dict[str, Any]]:
    rows = fetch_all(
        "SELECT COLUMN_NAME AS name, IS_NULLABLE AS is_nullable, COLUMN_TYPE AS column_type "
        "FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return {
        str(row.get("name") or "").lower(): {
            "is_nullable": str(row.get("is_nullable") or "").upper() == "YES",
            "column_type": str(row.get("column_type") or ""),
        }
        for row in rows
    }


def _existing_indexes(table_name: str) -> set[str]:
    rows = fetch_all(
        "SELECT DISTINCT INDEX_NAME AS name FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return {str(row.get("name") or "").lower() for row in rows}


def _existing_constraints(table_name: str) -> set[str]:
    rows = fetch_all(
        "SELECT CONSTRAINT_NAME AS name FROM information_schema.TABLE_CONSTRAINTS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table_name,),
    )
    return {str(row.get("name") or "").lower() for row in rows}


def ensure_translation_tables(cur: Any | None = None) -> list[str]:
    """Idempotently create/upgrade recipe_translations and ingredient_translations."""
    added: list[str] = []
    has_recipe_trans = _table_exists("recipe_translations")
    has_ing_trans = _table_exists("ingredient_translations")

    def _apply(db_cur: Any) -> None:
        db_cur.execute(RECIPE_TRANSLATIONS_DDL)
        if not has_recipe_trans:
            added.append("recipe_translations")
        else:
            cols = _existing_columns("recipe_translations")
            idxs = _existing_indexes("recipe_translations")
            if "is_primary" not in cols:
                db_cur.execute("ALTER TABLE recipe_translations ADD COLUMN is_primary TINYINT(1) NOT NULL DEFAULT 1 AFTER normalized_name")
                added.append("recipe_translations.is_primary")
            if "rejection_reason" not in cols:
                db_cur.execute("ALTER TABLE recipe_translations ADD COLUMN rejection_reason VARCHAR(500) NULL DEFAULT NULL AFTER verification_status")
                added.append("recipe_translations.rejection_reason")
            if "error_message" not in cols:
                db_cur.execute("ALTER TABLE recipe_translations ADD COLUMN error_message VARCHAR(500) NULL DEFAULT NULL AFTER rejection_reason")
                added.append("recipe_translations.error_message")
            if "source_text_hash" not in cols:
                db_cur.execute("ALTER TABLE recipe_translations ADD COLUMN source_text_hash CHAR(64) NULL DEFAULT NULL AFTER error_message")
                added.append("recipe_translations.source_text_hash")
            if "uq_recipe_trans_dedup" not in idxs:
                db_cur.execute("ALTER TABLE recipe_translations ADD UNIQUE KEY uq_recipe_trans_dedup (recipe_id, language_code, normalized_name(191))")
                added.append("recipe_translations.uq_recipe_trans_dedup")
            if "ix_recipe_trans_search" not in idxs:
                db_cur.execute("ALTER TABLE recipe_translations ADD KEY ix_recipe_trans_search (language_code, verification_status, normalized_name(191))")
                added.append("recipe_translations.ix_recipe_trans_search")
            if "ix_recipe_trans_recipe_status" not in idxs:
                db_cur.execute("ALTER TABLE recipe_translations ADD KEY ix_recipe_trans_recipe_status (recipe_id, verification_status)")
                added.append("recipe_translations.ix_recipe_trans_recipe_status")
            if "ix_recipe_trans_status_created" not in idxs:
                db_cur.execute("ALTER TABLE recipe_translations ADD KEY ix_recipe_trans_status_created (verification_status, created_at)")
                added.append("recipe_translations.ix_recipe_trans_status_created")
            if "ix_recipe_trans_reviewed" not in idxs:
                db_cur.execute("ALTER TABLE recipe_translations ADD KEY ix_recipe_trans_reviewed (reviewed_at)")
                added.append("recipe_translations.ix_recipe_trans_reviewed")

        db_cur.execute(INGREDIENT_TRANSLATIONS_DDL)
        if not has_ing_trans:
            added.append("ingredient_translations")
        else:
            cols = _existing_columns("ingredient_translations")
            idxs = _existing_indexes("ingredient_translations")
            if "is_primary" not in cols:
                db_cur.execute("ALTER TABLE ingredient_translations ADD COLUMN is_primary TINYINT(1) NOT NULL DEFAULT 1 AFTER normalized_name")
                added.append("ingredient_translations.is_primary")
            if "rejection_reason" not in cols:
                db_cur.execute("ALTER TABLE ingredient_translations ADD COLUMN rejection_reason VARCHAR(500) NULL DEFAULT NULL AFTER verification_status")
                added.append("ingredient_translations.rejection_reason")
            if "error_message" not in cols:
                db_cur.execute("ALTER TABLE ingredient_translations ADD COLUMN error_message VARCHAR(500) NULL DEFAULT NULL AFTER rejection_reason")
                added.append("ingredient_translations.error_message")
            if "source_text_hash" not in cols:
                db_cur.execute("ALTER TABLE ingredient_translations ADD COLUMN source_text_hash CHAR(64) NULL DEFAULT NULL AFTER error_message")
                added.append("ingredient_translations.source_text_hash")
            if "uq_ingredient_trans_dedup" not in idxs:
                db_cur.execute("ALTER TABLE ingredient_translations ADD UNIQUE KEY uq_ingredient_trans_dedup (ingredient_id, language_code, normalized_name(191))")
                added.append("ingredient_translations.uq_ingredient_trans_dedup")
            if "ix_ingredient_trans_search" not in idxs:
                db_cur.execute("ALTER TABLE ingredient_translations ADD KEY ix_ingredient_trans_search (language_code, verification_status, normalized_name(191))")
                added.append("ingredient_translations.ix_ingredient_trans_search")
            if "ix_ingredient_trans_ing_status" not in idxs:
                db_cur.execute("ALTER TABLE ingredient_translations ADD KEY ix_ingredient_trans_ing_status (ingredient_id, verification_status)")
                added.append("ingredient_translations.ix_ingredient_trans_ing_status")
            if "ix_ingredient_trans_status_created" not in idxs:
                db_cur.execute("ALTER TABLE ingredient_translations ADD KEY ix_ingredient_trans_status_created (verification_status, created_at)")
                added.append("ingredient_translations.ix_ingredient_trans_status_created")
            if "ix_ingredient_trans_reviewed" not in idxs:
                db_cur.execute("ALTER TABLE ingredient_translations ADD KEY ix_ingredient_trans_reviewed (reviewed_at)")
                added.append("ingredient_translations.ix_ingredient_trans_reviewed")

    if cur is not None:
        _apply(cur)
    else:
        with transaction() as (_, own_cur):
            _apply(own_cur)
    return added


_COMMENT_MODERATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("status", "VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW' AFTER `comment`"),
    ("normalized_comment", "TEXT NULL DEFAULT NULL AFTER `status`"),
    ("content_hash", "CHAR(64) NULL DEFAULT NULL AFTER `normalized_comment`"),
    ("ai_decision", "VARCHAR(32) NULL DEFAULT NULL AFTER `content_hash`"),
    ("moderation_source", "VARCHAR(32) NOT NULL DEFAULT 'hybrid' AFTER `ai_decision`"),
    ("moderation_categories_json", "LONGTEXT NULL DEFAULT NULL AFTER `moderation_source`"),
    ("moderation_severity", "VARCHAR(16) NOT NULL DEFAULT 'none' AFTER `moderation_categories_json`"),
    ("moderation_confidence", "DECIMAL(4,3) NULL DEFAULT NULL AFTER `moderation_severity`"),
    ("moderation_reason_codes_json", "LONGTEXT NULL DEFAULT NULL AFTER `moderation_confidence`"),
    ("moderation_reason_summary", "VARCHAR(500) NULL DEFAULT NULL AFTER `moderation_reason_codes_json`"),
    ("moderation_result_json", "LONGTEXT NULL DEFAULT NULL AFTER `moderation_reason_summary`"),
    ("policy_version", "VARCHAR(32) NOT NULL DEFAULT 'MOD-v1.0' AFTER `moderation_result_json`"),
    ("requires_human_review", "TINYINT(1) NOT NULL DEFAULT 1 AFTER `policy_version`"),
    ("is_edited", "TINYINT(1) NOT NULL DEFAULT 0 AFTER `requires_human_review`"),
    ("edited_at", "DATETIME NULL DEFAULT NULL AFTER `is_edited`"),
    ("approved_at", "DATETIME NULL DEFAULT NULL AFTER `edited_at`"),
    ("reviewed_by", "INT NULL DEFAULT NULL AFTER `approved_at`"),
    ("reviewed_at", "DATETIME NULL DEFAULT NULL AFTER `reviewed_by`"),
    ("moderation_note", "VARCHAR(500) NULL DEFAULT NULL AFTER `reviewed_at`"),
    ("updated_at", "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP AFTER `created_at`"),
)

_COMMENT_MODERATION_INDEXES: tuple[tuple[str, str], ...] = (
    ("ix_comments_status_created", "(`status`, `created_at`)"),
    ("ix_comments_recipe_status_created", "(`recipe_id`, `status`, `created_at`)"),
    ("ix_comments_user_created", "(`user_id`, `created_at`)"),
    ("ix_comments_severity_status", "(`moderation_severity`, `status`)"),
)


def ensure_comment_moderation_schema(cur: Any | None = None) -> list[str]:
    """Idempotently add comment moderation columns/indexes, backfill legacy rows once, and create audit log table."""
    added: list[str] = []
    comment_cols = _existing_columns("comments")
    comment_indexes = _existing_indexes("comments")
    comment_constraints = _existing_constraints("comments")
    has_logs_table = _table_exists("comment_moderation_logs")
    had_status_column = "status" in comment_cols

    def _apply(db_cur: Any) -> None:
        for col_name, col_def in _COMMENT_MODERATION_COLUMNS:
            if col_name not in comment_cols:
                db_cur.execute(f"ALTER TABLE comments ADD COLUMN `{col_name}` {col_def}")
                added.append(f"comments.{col_name}")

        for idx_name, idx_cols in _COMMENT_MODERATION_INDEXES:
            if idx_name not in comment_indexes:
                db_cur.execute(f"ALTER TABLE comments ADD KEY `{idx_name}` {idx_cols}")
                added.append(f"comments.{idx_name}")

        if "fk_comments_reviewed_by" not in comment_constraints:
            db_cur.execute(
                "ALTER TABLE comments ADD CONSTRAINT `fk_comments_reviewed_by` "
                "FOREIGN KEY (`reviewed_by`) REFERENCES `users` (`user_id`) ON DELETE SET NULL"
            )
            added.append("comments.fk_comments_reviewed_by")

        if not had_status_column:
            db_cur.execute(
                "UPDATE comments SET "
                "status = 'APPROVED', "
                "approved_at = COALESCE(approved_at, created_at, UTC_TIMESTAMP()), "
                "moderation_source = 'legacy', "
                "ai_decision = 'ALLOW_TO_REVIEW', "
                "moderation_severity = 'none', "
                "requires_human_review = 0, "
                "content_hash = COALESCE(content_hash, SHA2(LOWER(TRIM(comment)), 256)) "
                "WHERE moderation_result_json IS NULL"
            )
            if db_cur.rowcount:
                added.append(f"backfill.comments_legacy({db_cur.rowcount})")

        db_cur.execute(COMMENT_MODERATION_LOGS_DDL)
        if not has_logs_table:
            added.append("comment_moderation_logs")

    if cur is not None:
        _apply(cur)
    else:
        with transaction() as (_, own_cur):
            _apply(own_cur)
    return added


def ensure_editorial_tables(cur: Any | None = None) -> list[str]:
    """Idempotently create recipe_editorial_queue and recipe_editorial_revisions."""
    added: list[str] = []
    has_queue = _table_exists("recipe_editorial_queue")
    has_rev = _table_exists("recipe_editorial_revisions")

    def _apply(db_cur: Any) -> None:
        db_cur.execute(RECIPE_EDITORIAL_QUEUE_DDL)
        if not has_queue:
            added.append("recipe_editorial_queue")
        db_cur.execute(RECIPE_EDITORIAL_REVISIONS_DDL)
        if not has_rev:
            added.append("recipe_editorial_revisions")

    if cur is not None:
        _apply(cur)
    else:
        with transaction() as (_, own_cur):
            _apply(own_cur)
    return added


def ensure_runtime_schema() -> dict[str, Any]:
    """Safely ensure new columns, nutrition tables, and backfills exist without dropping or corrupting data."""
    changes: list[str] = []
    cat_cols = _existing_columns("categories")
    rec_cols = _existing_columns("recipes")
    user_cols = _existing_columns("users")
    ing_cols = _existing_columns("ingredients")
    ri_cols = _existing_columns("recipe_ingredients")
    ing_indexes = _existing_indexes("ingredients")
    ing_constraints = _existing_constraints("ingredients")
    rec_indexes = _existing_indexes("recipes")

    has_otps_table = _table_exists("password_reset_otps")
    has_rate_limits_table = _table_exists("otp_rate_limits")
    has_recipe_ratings = _table_exists("recipe_ratings")
    has_lookup_log_table = _table_exists("nutrition_lookup_log")
    has_notifications_table = _table_exists("user_notifications")

    with transaction() as (_, cur):
        if "recipe_count" not in cat_cols:
            cur.execute("ALTER TABLE categories ADD COLUMN recipe_count INT NOT NULL DEFAULT 0")
            changes.append("categories.recipe_count")
        if "rejection_reason" not in rec_cols:
            cur.execute("ALTER TABLE recipes ADD COLUMN rejection_reason VARCHAR(500) NULL DEFAULT NULL AFTER status")
            changes.append("recipes.rejection_reason")
        if "must_change_password" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN must_change_password TINYINT(1) NOT NULL DEFAULT 0 AFTER status")
            changes.append("users.must_change_password")
        if "lock_reason" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN lock_reason VARCHAR(500) NULL DEFAULT NULL AFTER status")
            changes.append("users.lock_reason")
        if "locked_at" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN locked_at DATETIME NULL DEFAULT NULL AFTER lock_reason")
            changes.append("users.locked_at")
        if "failed_login_attempts" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INT NOT NULL DEFAULT 0 AFTER must_change_password")
            changes.append("users.failed_login_attempts")
        if "login_locked_until" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN login_locked_until DATETIME NULL DEFAULT NULL AFTER failed_login_attempts")
            changes.append("users.login_locked_until")

        # --- Ingredients table extensions ---
        if "aliases_json" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN aliases_json LONGTEXT NULL DEFAULT NULL AFTER ingredient_name")
            changes.append("ingredients.aliases_json")
        if "base_unit" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN base_unit ENUM('g','ml') NOT NULL DEFAULT 'g' AFTER unit")
            changes.append("ingredients.base_unit")
        if "nutrition_status" not in ing_cols:
            cur.execute(
                "ALTER TABLE ingredients ADD COLUMN "
                "nutrition_status ENUM('pending_lookup','lookup_failed','pending_verification','verified','rejected') "
                "NOT NULL DEFAULT 'verified' AFTER is_popular"
            )
            changes.append("ingredients.nutrition_status")
        if "data_source" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN data_source VARCHAR(255) NULL DEFAULT NULL AFTER nutrition_status")
            changes.append("ingredients.data_source")
        if "source_url" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN source_url VARCHAR(1000) NULL DEFAULT NULL AFTER data_source")
            changes.append("ingredients.source_url")
        if "verified_by" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN verified_by INT NULL DEFAULT NULL AFTER source_url")
            changes.append("ingredients.verified_by")
        if "verified_at" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN verified_at DATETIME NULL DEFAULT NULL AFTER verified_by")
            changes.append("ingredients.verified_at")
        if "last_lookup_at" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN last_lookup_at DATETIME NULL DEFAULT NULL AFTER verified_at")
            changes.append("ingredients.last_lookup_at")
        if "lookup_error" not in ing_cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN lookup_error VARCHAR(500) NULL DEFAULT NULL AFTER last_lookup_at")
            changes.append("ingredients.lookup_error")

        for macro_col in ("calories", "protein", "fat", "carbs", "fiber"):
            if macro_col in ing_cols and not ing_cols[macro_col]["is_nullable"]:
                cur.execute(f"ALTER TABLE ingredients MODIFY COLUMN `{macro_col}` DECIMAL(8,2) NULL DEFAULT NULL")
                changes.append(f"ingredients.{macro_col}_nullable")

        if "ix_ingredients_nutrition_status" not in ing_indexes:
            cur.execute("ALTER TABLE ingredients ADD KEY ix_ingredients_nutrition_status (nutrition_status)")
            changes.append("ingredients.ix_ingredients_nutrition_status")
        if "fk_ingredients_verified_by" not in ing_constraints:
            cur.execute(
                "ALTER TABLE ingredients ADD CONSTRAINT fk_ingredients_verified_by "
                "FOREIGN KEY (verified_by) REFERENCES users (user_id) ON DELETE SET NULL"
            )
            changes.append("ingredients.fk_ingredients_verified_by")

        # --- Recipes table extensions ---
        if "calories" in rec_cols and not rec_cols["calories"]["is_nullable"]:
            cur.execute("ALTER TABLE recipes MODIFY COLUMN calories INT NULL DEFAULT NULL")
            changes.append("recipes.calories_nullable")
        for macro_col in ("protein", "carbs", "fat", "fiber"):
            if macro_col in rec_cols and not rec_cols[macro_col]["is_nullable"]:
                cur.execute(f"ALTER TABLE recipes MODIFY COLUMN `{macro_col}` DECIMAL(8,2) NULL DEFAULT NULL")
                changes.append(f"recipes.{macro_col}_nullable")

        # Keep recipes.nutrition_status as VARCHAR when already present; add as VARCHAR(32) on fresh DB.
        if "nutrition_status" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN "
                "nutrition_status VARCHAR(32) NOT NULL DEFAULT 'complete' AFTER fiber"
            )
            changes.append("recipes.nutrition_status")
        if "nutrition_missing_json" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN nutrition_missing_json LONGTEXT NULL DEFAULT NULL AFTER nutrition_status"
            )
            changes.append("recipes.nutrition_missing_json")
        if "nutrition_calculated_at" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN nutrition_calculated_at DATETIME NULL DEFAULT NULL AFTER nutrition_missing_json"
            )
            changes.append("recipes.nutrition_calculated_at")
        if "clarification_note" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN clarification_note VARCHAR(500) NULL DEFAULT NULL AFTER rejection_reason"
            )
            changes.append("recipes.clarification_note")
        if "clarification_requested_at" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN clarification_requested_at DATETIME NULL DEFAULT NULL AFTER clarification_note"
            )
            changes.append("recipes.clarification_requested_at")
        if "clarification_requested_by" not in rec_cols:
            cur.execute(
                "ALTER TABLE recipes ADD COLUMN clarification_requested_by INT NULL DEFAULT NULL AFTER clarification_requested_at"
            )
            changes.append("recipes.clarification_requested_by")
        if "ix_recipes_nutrition_status" not in rec_indexes:
            cur.execute("ALTER TABLE recipes ADD KEY ix_recipes_nutrition_status (nutrition_status)")
            changes.append("recipes.ix_recipes_nutrition_status")

        # --- Recipe ingredients extensions ---
        ri_needs_backfill = ("quantity" not in ri_cols) or ("unit_status" not in ri_cols)
        if "quantity" not in ri_cols:
            cur.execute("ALTER TABLE recipe_ingredients ADD COLUMN quantity DECIMAL(10,3) NULL DEFAULT NULL AFTER amount")
            changes.append("recipe_ingredients.quantity")
        if "unit_status" not in ri_cols:
            cur.execute(
                "ALTER TABLE recipe_ingredients ADD COLUMN "
                "unit_status ENUM('valid','unsupported','missing') NOT NULL DEFAULT 'valid' AFTER unit"
            )
            changes.append("recipe_ingredients.unit_status")

        # --- Existing & new tables ---
        cur.execute(_CHATBOT_KNOWLEDGE_BASE_DDL)
        cur.execute(_CHATBOT_SYNONYMS_DDL)
        cur.execute(_CHATBOT_LEARNED_QA_DDL)
        cur.execute(_PASSWORD_RESET_OTPS_DDL)
        if not has_otps_table:
            changes.append("password_reset_otps")
        cur.execute(_OTP_RATE_LIMITS_DDL)
        if not has_rate_limits_table:
            changes.append("otp_rate_limits")
        cur.execute(_RECIPE_RATINGS_DDL)
        if not has_recipe_ratings:
            changes.append("recipe_ratings")
            cur.execute(
                "INSERT IGNORE INTO recipe_ratings (recipe_id, user_id, rating, created_at, updated_at) "
                "SELECT c.recipe_id, c.user_id, c.rating, c.created_at, c.created_at "
                "FROM comments c "
                "JOIN recipes r ON r.recipe_id = c.recipe_id "
                "WHERE c.rating BETWEEN 1 AND 5 "
                "AND (r.created_by IS NULL OR c.user_id <> r.created_by)"
            )
        changes.extend(ensure_translation_tables(cur))
        changes.extend(ensure_editorial_tables(cur))
        changes.extend(ensure_comment_moderation_schema(cur))
        cur.execute(_NUTRITION_LOOKUP_LOG_DDL)
        if not has_lookup_log_table:
            changes.append("nutrition_lookup_log")
        cur.execute(_USER_NOTIFICATIONS_DDL)
        if not has_notifications_table:
            changes.append("user_notifications")

        qa_cols = _existing_columns("chatbot_learned_qa")
        if "matched_recipe_ids" not in qa_cols:
            cur.execute("ALTER TABLE chatbot_learned_qa ADD COLUMN matched_recipe_ids VARCHAR(255) NULL DEFAULT NULL AFTER keywords_text")
            changes.append("chatbot_learned_qa.matched_recipe_ids")

        # --- Idempotent backfills ---
        # 1. Seeded / pre-migration ingredients backfill
        cur.execute(
            "UPDATE ingredients SET "
            "base_unit = CASE WHEN LOWER(unit) LIKE '%ml%' OR LOWER(unit) LIKE '%lít%' OR LOWER(unit) LIKE '%lit%' THEN 'ml' ELSE 'g' END, "
            "nutrition_status = 'verified', "
            "data_source = 'CookMate Seeded Database' "
            "WHERE data_source IS NULL "
            "AND nutrition_status = 'verified' "
            "AND last_lookup_at IS NULL "
            "AND verified_at IS NULL "
            "AND (calories IS NOT NULL OR protein IS NOT NULL OR fat IS NOT NULL OR carbs IS NOT NULL OR fiber IS NOT NULL)"
        )
        if cur.rowcount:
            changes.append(f"backfill.ingredients({cur.rowcount})")

        # 2. recipe_ingredients quantity + unit_status backfill (only when newly added)
        if ri_needs_backfill:
            cur.execute(
                "SELECT ri.id, ri.amount, ri.unit, i.base_unit "
                "FROM recipe_ingredients ri "
                "LEFT JOIN ingredients i ON i.ingredient_id = ri.ingredient_id"
            )
            ri_rows = list(cur.fetchall())
            for ri in ri_rows:
                conv = convert_quantity_to_base(ri.get("amount"), ri.get("unit"), base_unit=ri.get("base_unit"))
                cur.execute(
                    "UPDATE recipe_ingredients SET quantity = %s, unit_status = %s WHERE id = %s",
                    (conv["quantity"], conv["unitStatus"], int(ri["id"])),
                )
            if ri_rows:
                changes.append(f"backfill.recipe_ingredients({len(ri_rows)})")

        # 3. Seeded recipes (1..300) backfill: preserve exact existing macros and mark complete
        cur.execute(
            "UPDATE recipes SET "
            "nutrition_status = 'complete', "
            "nutrition_missing_json = NULL, "
            "nutrition_calculated_at = COALESCE(updated_at, created_at, UTC_TIMESTAMP()) "
            "WHERE nutrition_calculated_at IS NULL "
            "AND (recipe_id <= 300 OR (source_type = 'DB' AND (calories > 0 OR protein > 0 OR carbs > 0 OR fat > 0 OR fiber > 0)))"
        )
        if cur.rowcount:
            changes.append(f"backfill.seeded_recipes({cur.rowcount})")

        # 4. Remaining recipes deterministic calculation / NULL fix
        cur.execute("SELECT recipe_id FROM recipes WHERE nutrition_calculated_at IS NULL ORDER BY recipe_id")
        pending_rec_ids = [int(r["recipe_id"]) for r in cur.fetchall()]
        for rid in pending_rec_ids:
            recalculate_recipe_nutrition(rid, cur=cur)
        if pending_rec_ids:
            changes.append(f"backfill.user_recipes({len(pending_rec_ids)})")

        cur.execute(
            "DELETE FROM chatbot_learned_qa WHERE answer_text LIKE '%chưa có trong CSDL%' "
            "OR answer_text LIKE '%Gợi ý tự nấu%' OR answer_text LIKE '%tự nấu do%'"
        )
        cur.execute(
            "UPDATE recipes r "
            "LEFT JOIN ("
            "  SELECT recipe_id, COUNT(*) AS cnt, ROUND(AVG(rating), 2) AS avg_rating "
            "  FROM recipe_ratings GROUP BY recipe_id"
            ") agg ON agg.recipe_id = r.recipe_id "
            "SET r.review_count = COALESCE(agg.cnt, 0), "
            "    r.rating = COALESCE(agg.avg_rating, 0.00)"
        )
        cur.execute(
            "UPDATE categories c SET recipe_count = ("
            "SELECT COUNT(*) FROM recipes r WHERE r.category_id = c.category_id AND r.status = 'APPROVED'"
            ")"
        )
    if changes:
        logger.info("[SCHEMA] Applied runtime schema upgrades: %s", ",".join(changes))
    return {"ok": True, "added_columns": changes}
