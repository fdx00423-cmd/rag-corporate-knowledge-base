CREATE TABLE `users` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `username` VARCHAR(255) UNIQUE NOT NULL,
    `password_hash` VARCHAR(255) NOT NULL,
    `role` VARCHAR(128) NOT NULL,
    `active` BIGINT NOT NULL DEFAULT 1,
    `token_version` BIGINT NOT NULL DEFAULT 0,
    `department_session_from` BIGINT,
    `department_session_to` BIGINT,
    `department` VARCHAR(128),
    `department_admin` BIGINT NOT NULL DEFAULT 0,
    CHECK(role IN ('admin', 'user'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `knowledge_bases` (
    `visibility` VARCHAR(16) NOT NULL DEFAULT 'admin',
    `department` VARCHAR(80),
    CONSTRAINT kb_visibility_enum CHECK (visibility IN ('public','department','admin')),
    CONSTRAINT kb_visibility_department CHECK ((visibility='department' AND department IS NOT NULL
        AND char_length(trim(department)) BETWEEN 1 AND 80 AND department=trim(department))
        OR (visibility IN ('public','admin') AND department IS NULL)),
    `id` VARCHAR(128) PRIMARY KEY,
    `name` VARCHAR(255) NOT NULL,
    `description` LONGTEXT NOT NULL,
    `deleting` BIGINT NOT NULL DEFAULT 0,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `change_seq` BIGINT NOT NULL DEFAULT 0,
    `protocol_version` BIGINT,
    `epoch` BIGINT,
    `ready` BIGINT NOT NULL DEFAULT 0,
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE,
    CHECK(change_seq >= 0),
    CHECK(protocol_version IS NULL OR (protocol_version>=1)),
    CHECK(epoch IS NULL OR (epoch>=1)),
    CHECK(ready IN (0,1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `policy_forecasts` (
    id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL,
    binding VARCHAR(64) NOT NULL, forecast LONGTEXT NOT NULL, created_at DOUBLE NOT NULL,
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `documents` (
    `gap_review_origin` VARCHAR(16),
    `policy_publication` LONGTEXT,
    `release_impact` LONGTEXT,
    `impact_pending` BIGINT NOT NULL DEFAULT 0,
    `id` VARCHAR(128) PRIMARY KEY,
    `kb_id` VARCHAR(128) NOT NULL,
    `filename` VARCHAR(255) NOT NULL,
    `content` LONGBLOB NOT NULL,
    `content_digest` VARCHAR(64),
    `status` VARCHAR(48) NOT NULL DEFAULT 'queued',
    `error` LONGTEXT,
    `chunk_count` BIGINT NOT NULL DEFAULT 0,
    `version` BIGINT NOT NULL DEFAULT 1,
    `classification` VARCHAR(128) NOT NULL DEFAULT 'shared',
    `department` VARCHAR(128) COLLATE utf8mb4_0900_bin,
    KEY `documents_department` (`kb_id`, `department`, `status`),
    KEY `documents_kb_content_digest` (`kb_id`, `content_digest`),
    `source_url` LONGTEXT,
    `source_indexed` BIGINT NOT NULL DEFAULT 0,
    `index_generation` VARCHAR(128),
    `change_revision` BIGINT NOT NULL DEFAULT 0,
    `current_task_generation` BIGINT NOT NULL DEFAULT 0,
    `published_index_attempt_no` BIGINT,
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE,
    CHECK(classification IN ('shared','restricted')),
    CHECK(change_revision >= 0),
    CHECK(current_task_generation>=0),
    CHECK(published_index_attempt_no IS NULL OR
        (published_index_attempt_no>0
         AND index_generation IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `conversations` (
    `id` VARCHAR(128) PRIMARY KEY,
    `user_id` BIGINT NOT NULL,
    `kb_id` VARCHAR(128) NOT NULL,
    `title` VARCHAR(255) NOT NULL DEFAULT '新会话',
    `memory_question_id` BIGINT,
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `messages` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `conversation_id` VARCHAR(128) NOT NULL,
    `role` VARCHAR(128) NOT NULL,
    `content` LONGTEXT NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'done',
    `citations` LONGTEXT NOT NULL DEFAULT ('[]'),
    `citation_status` VARCHAR(128),
    `question_department` VARCHAR(128),
    `asked_at` VARCHAR(128),
    `graph_thread_id` VARCHAR(160),
    `graph_initial_state` LONGTEXT,
    `open_conversation` VARCHAR(128) GENERATED ALWAYS AS (CASE WHEN status='streaming' THEN conversation_id END) VIRTUAL UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `audit_events` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `actor` VARCHAR(128) NOT NULL,
    `action` VARCHAR(128) NOT NULL,
    `target` VARCHAR(255) NOT NULL,
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `source` VARCHAR(128) NOT NULL DEFAULT 'legacy',
    `reason_code` VARCHAR(48),
    CHECK(source IN ('legacy','http','cli'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `document_chunks` (
    `chunk_id` VARCHAR(128) PRIMARY KEY,
    `document_id` VARCHAR(128) NOT NULL,
    `version` BIGINT NOT NULL,
    `locator` LONGTEXT NOT NULL,
    `excerpt` LONGTEXT NOT NULL,
    `digest` VARCHAR(128) NOT NULL,
    `indexed_at` VARCHAR(128),
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `citation_checks` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `conversation_id` VARCHAR(128) NOT NULL,
    `message_id` BIGINT NOT NULL,
    `number` BIGINT,
    `chunk_id` VARCHAR(128),
    `result` VARCHAR(128) NOT NULL,
    `reason` VARCHAR(128),
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `confidence_events` (
    `id` VARCHAR(128) PRIMARY KEY,
    `conversation_id` VARCHAR(128) NOT NULL,
    `message_id` BIGINT NOT NULL,
    `state` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `level` VARCHAR(128),
    `score` DOUBLE,
    `raw_score` DOUBLE,
    `signals` LONGTEXT,
    `reason_codes` LONGTEXT NOT NULL DEFAULT ('[]'),
    `thresholds` LONGTEXT NOT NULL,
    `rule_version` VARCHAR(128) NOT NULL,
    `disposition` VARCHAR(128),
    `clarification` LONGTEXT,
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `question_message_id` BIGINT,
    UNIQUE(conversation_id, message_id),
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `review_tickets` (
    `id` VARCHAR(128) PRIMARY KEY,
    `event_id` VARCHAR(128) UNIQUE,
    `conversation_id` VARCHAR(128) NOT NULL,
    `owner_id` BIGINT NOT NULL,
    `question` LONGTEXT NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `retest_version` BIGINT,
    `department_key` VARCHAR(64),
    `answer_message_id` BIGINT,
    `department` VARCHAR(128),
    `assignee_id` BIGINT,
    `handler_id` BIGINT,
    `accepted_at` VARCHAR(128),
    `result` LONGTEXT,
    `resolved_at` VARCHAR(128),
    `closed_at` VARCHAR(128),
    `return_note` LONGTEXT,
    `revision` BIGINT NOT NULL DEFAULT 0,
    CHECK(status IN ('pending','in_progress','resolved'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `review_ticket_answers` (
    answer_id BIGINT PRIMARY KEY,
    ticket_id VARCHAR(128) NOT NULL,
    FOREIGN KEY (answer_id) REFERENCES messages(id) ON DELETE CASCADE,
    FOREIGN KEY (ticket_id) REFERENCES review_tickets(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `answer_feedback` (
    `conversation_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `user_id` BIGINT NOT NULL,
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `reaction` VARCHAR(128) NOT NULL DEFAULT 'down',
    PRIMARY KEY(conversation_id, answer_message_id),
    CHECK(reaction IN ('up','down'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `knowledge_gaps` (
    `feedback_hold_at` VARCHAR(48),
    `regression_baseline` LONGTEXT,
    `regression_report` LONGTEXT,
    `regression_job` LONGTEXT,
    `regression_trigger` LONGTEXT,
    `regression_boundaries` LONGTEXT,
    `policy_review_signature` VARCHAR(64),
    `id` VARCHAR(128) PRIMARY KEY,
    `domain` VARCHAR(128) NOT NULL,
    `topic` VARCHAR(128) NOT NULL,
    `suggested_type` VARCHAR(128) NOT NULL,
    `rule_version` VARCHAR(128) NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `updated_at` VARCHAR(128),
    `updated_by` VARCHAR(128),
    `closed_at` VARCHAR(128),
    `note` LONGTEXT NOT NULL DEFAULT (''),
    `owner_department` VARCHAR(128),
    `assigned_username` VARCHAR(128),
    `open_stage` VARCHAR(48),
    `revision` BIGINT NOT NULL DEFAULT 0,
    `document_id` VARCHAR(128),
    `document_version` BIGINT,
    `document_refs` LONGTEXT,
    `submitted_by` VARCHAR(128),
    `submission_note` LONGTEXT,
    `auto_review` LONGTEXT,
    `ticket_review_signature` VARCHAR(64),
    `revalidation_generation` LONGTEXT,
    `revalidated_at` VARCHAR(128),
    `revalidation_result` VARCHAR(48),
    `revalidation_evidence` LONGTEXT,
    `revalidation_reason` LONGTEXT,
    `resolved_by` VARCHAR(128),
    CHECK(status IN ('pending','resolved','ignored'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `gap_occurrences` (
    `resolution_notice` LONGTEXT,
    `resolution_feedback` LONGTEXT,
    `conversation_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `question_message_id` BIGINT NOT NULL,
    `gap_id` VARCHAR(128) NOT NULL,
    `department` VARCHAR(128) NOT NULL,
    `sample` LONGTEXT NOT NULL,
    `triggers` LONGTEXT NOT NULL,
    `citation_issue` BIGINT NOT NULL DEFAULT 0,
    `first_seen` VARCHAR(128) NOT NULL,
    `last_seen` VARCHAR(128) NOT NULL,
    PRIMARY KEY(conversation_id, answer_message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `retrieval_traces` (
    `conversation_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `trace` LONGTEXT NOT NULL,
    PRIMARY KEY(conversation_id, answer_message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `feedback_revisions` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `conversation_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `user_id` BIGINT NOT NULL,
    `kind` VARCHAR(128) NOT NULL,
    `version` BIGINT NOT NULL,
    `payload` LONGTEXT NOT NULL,
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    UNIQUE(conversation_id, answer_message_id, kind, version),
    CHECK(kind IN ('reaction','correction'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `badcases` (
    `id` VARCHAR(128) PRIMARY KEY,
    `conversation_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `cause` VARCHAR(128),
    `tags` LONGTEXT NOT NULL DEFAULT ('[]'),
    `review_refs` LONGTEXT,
    `note` LONGTEXT NOT NULL DEFAULT (''),
    `updated_by` VARCHAR(128),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    UNIQUE(conversation_id, answer_message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `evaluation_samples` (
    `id` VARCHAR(128) PRIMARY KEY,
    `badcase_id` VARCHAR(128) NOT NULL,
    `version` BIGINT NOT NULL,
    `fingerprint` VARCHAR(128) NOT NULL,
    `correction_id` BIGINT,
    `question` LONGTEXT NOT NULL,
    `expected_action` VARCHAR(128) NOT NULL,
    `expected_answer` LONGTEXT NOT NULL,
    `citations` LONGTEXT NOT NULL,
    `cause` VARCHAR(128) NOT NULL,
    `reviewed_by` VARCHAR(128) NOT NULL,
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `initial_state` VARCHAR(16),
    `initial_token` VARCHAR(32),
    `initial_due` DOUBLE,
    `initial_run_id` VARCHAR(128),
    UNIQUE(badcase_id, version),
    UNIQUE(badcase_id, fingerprint),
    `_sqlite_order` BIGINT NOT NULL AUTO_INCREMENT UNIQUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `evaluation_runs` (
    `run_id` VARCHAR(128) PRIMARY KEY,
    `run_at` VARCHAR(32) NOT NULL,
    `run_by` VARCHAR(255) NOT NULL,
    `model_name` VARCHAR(255) NOT NULL,
    `model_version` LONGTEXT NOT NULL,
    `prompt_version` VARCHAR(128) NOT NULL,
    `prompt_digest` VARCHAR(64) NOT NULL,
    `metrics` LONGTEXT NOT NULL,
    KEY `evaluation_runs_time` (`run_at`,`run_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `evaluation_results` (
    `run_id` VARCHAR(128) NOT NULL,
    `sample_id` VARCHAR(128) NOT NULL,
    `question` LONGTEXT NOT NULL,
    `actual_action` VARCHAR(32) NOT NULL,
    `actual_answer` LONGTEXT NOT NULL,
    `citations` LONGTEXT NOT NULL,
    `confidence` VARCHAR(32) NOT NULL,
    `reason_codes` LONGTEXT NOT NULL,
    `retrieval_ms` BIGINT NOT NULL,
    `model_ms` BIGINT NOT NULL,
    `sample_snapshot` LONGTEXT NOT NULL,
    `result` LONGTEXT NOT NULL,
    PRIMARY KEY (`run_id`,`sample_id`),
    KEY `evaluation_results_sample` (`sample_id`,`run_id`),
    FOREIGN KEY (`run_id`) REFERENCES `evaluation_runs` (`run_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `semantic_cache_entries` (
    `id` VARCHAR(128) PRIMARY KEY,
    `namespace` VARCHAR(128) NOT NULL,
    `query_fingerprint` VARCHAR(128) NOT NULL,
    `semantic_fingerprint` VARCHAR(128) NOT NULL,
    `guard` LONGTEXT NOT NULL,
    `embedding` LONGTEXT NOT NULL,
    `payload` LONGTEXT NOT NULL,
    `tokens` BIGINT NOT NULL,
    `token_basis` VARCHAR(128) NOT NULL,
    `created_at` DOUBLE NOT NULL,
    `expires_at` DOUBLE NOT NULL,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `kb_id` VARCHAR(128)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `cache_events` (
    `conversation_id` VARCHAR(128) NOT NULL,
    `message_id` BIGINT NOT NULL,
    `outcome` VARCHAR(128) NOT NULL,
    `reason` VARCHAR(128),
    `cache_id` VARCHAR(128),
    `similarity` DOUBLE,
    `saved_tokens` BIGINT NOT NULL DEFAULT 0,
    `token_basis` VARCHAR(128),
    `verdict` VARCHAR(128),
    `reviewed_by` VARCHAR(128),
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    PRIMARY KEY(conversation_id,message_id),
    CHECK(outcome IN ('hit','miss')),
    CHECK(verdict IN ('correct','incorrect'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `knowledge_changes` (
    `id` VARCHAR(128) PRIMARY KEY,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `kb_id` VARCHAR(128) NOT NULL,
    `document_id` VARCHAR(128) NOT NULL,
    `change_type` VARCHAR(128) NOT NULL,
    `prev_version_hash` VARCHAR(128) NOT NULL,
    `new_version_hash` VARCHAR(128) NOT NULL,
    `prev_version` BIGINT,
    `new_version` BIGINT,
    `change_seq` BIGINT NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'recorded_only',
    `attempts` BIGINT NOT NULL DEFAULT 0,
    `error_code` VARCHAR(128),
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    UNIQUE(document_id, change_type, prev_version_hash, new_version_hash),
    UNIQUE(id, tenant_id, kb_id),
    CHECK(change_type IN
                ('document_added','content_updated','document_deleted','classification_changed','reindexed')),
    CHECK(length(trim(prev_version_hash)) > 0),
    CHECK(length(trim(new_version_hash)) > 0),
    CHECK(prev_version >= 1),
    CHECK(new_version >= 1),
    CHECK(change_seq >= 1),
    CHECK(status IN
                ('recorded_only','pending_analysis','analyzing','completed','failed')),
    CHECK(attempts >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `answer_dependencies` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `answer_message_id` BIGINT NOT NULL,
    `document_id` VARCHAR(128) NOT NULL,
    `chunk_id` VARCHAR(128) NOT NULL,
    `version` BIGINT NOT NULL,
    `chunk_digest` VARCHAR(128) NOT NULL,
    `locator` LONGTEXT NOT NULL,
    `dependency_type` VARCHAR(128) NOT NULL DEFAULT 'citation',
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    UNIQUE(tenant_id, answer_message_id, document_id, chunk_id, version),
    CHECK(version >= 1),
    CHECK(dependency_type IN ('citation','retrieval','generated','cache_reuse','history_backfill'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `answer_freshness` (
    `answer_message_id` BIGINT PRIMARY KEY,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `status` VARCHAR(48) NOT NULL DEFAULT 'unknown',
    `reason_codes` LONGTEXT NOT NULL DEFAULT ('[]'),
    `checked_change_seq` BIGINT,
    `change_id` VARCHAR(128),
    `checked_at` VARCHAR(128),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `seq_source` VARCHAR(128) NOT NULL DEFAULT 'legacy_unverified',
    `seq_protocol_version` BIGINT,
    `seq_epoch` BIGINT,
    CHECK(status IN ('fresh','pending_review','invalid','unknown')),
    CHECK(checked_change_seq >= 0),
    CHECK(seq_source IN ('legacy_unverified','generated_verified','backfilled')),
    CHECK(seq_protocol_version IS NULL OR (seq_protocol_version>=1)),
    CHECK(seq_epoch IS NULL OR (seq_epoch>=1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `freshness_review_tasks` (
    `id` VARCHAR(128) PRIMARY KEY,
    `event_id` VARCHAR(128) NOT NULL,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `kb_id` VARCHAR(128) NOT NULL,
    `status` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `resolution` VARCHAR(128),
    `reviewed_change_seq` BIGINT,
    `reviewed_by` BIGINT,
    `reviewed_at` VARCHAR(128),
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    UNIQUE(event_id, tenant_id, kb_id),
    UNIQUE(id, event_id, tenant_id, kb_id),
    CHECK(status IN ('pending','in_progress','resolved')),
    CHECK(resolution IN ('confirmed','superseded','invalid')),
    CHECK(reviewed_change_seq >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `freshness_review_task_items` (
    `event_id` VARCHAR(128) NOT NULL,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `kb_id` VARCHAR(128) NOT NULL,
    `task_id` VARCHAR(128) NOT NULL,
    `answer_message_id` BIGINT NOT NULL,
    `owner_id` BIGINT NOT NULL,
    `impact_type` VARCHAR(128) NOT NULL,
    PRIMARY KEY(event_id, tenant_id, answer_message_id),
    CHECK(impact_type IN ('direct','potential'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `document_versions` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `kb_id` VARCHAR(128) NOT NULL,
    `document_id` VARCHAR(128) NOT NULL,
    `version` BIGINT NOT NULL,
    `filename` VARCHAR(255) NOT NULL,
    `classification` VARCHAR(128) NOT NULL,
    `content_digest` VARCHAR(128) NOT NULL,
    `content_size` BIGINT NOT NULL,
    `storage_path` LONGTEXT,
    `storage_status` VARCHAR(128) NOT NULL DEFAULT 'retained',
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    CHECK(storage_status='purged' OR length(trim(coalesce(storage_path,''))) > 0),
    UNIQUE(tenant_id, document_id, version),
    CHECK(version >= 1),
    CHECK(classification IN ('shared','restricted')),
    CHECK(content_size >= 0),
    CHECK(storage_status IN ('retained','archived','purged'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `document_version_chunks` (
    `version_id` BIGINT NOT NULL,
    `chunk_id` VARCHAR(128) NOT NULL,
    `locator` LONGTEXT NOT NULL,
    `excerpt` LONGTEXT NOT NULL,
    `digest` VARCHAR(128) NOT NULL,
    PRIMARY KEY(version_id, chunk_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `freshness_migration_progress` (
    `job_name` VARCHAR(128) NOT NULL,
    `rule_version` VARCHAR(128) NOT NULL,
    `upper_message_id` BIGINT NOT NULL,
    `last_message_id` BIGINT NOT NULL DEFAULT 0,
    `status` VARCHAR(48) NOT NULL DEFAULT 'pending',
    `scanned_count` BIGINT NOT NULL DEFAULT 0,
    `written_count` BIGINT NOT NULL DEFAULT 0,
    `error_code` VARCHAR(128),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    PRIMARY KEY(job_name, rule_version),
    CHECK(upper_message_id >= 0),
    CHECK(last_message_id >= 0 AND last_message_id <= upper_message_id),
    CHECK(status IN ('pending','running','paused','completed','failed')),
    CHECK(scanned_count >= 0),
    CHECK(written_count >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `cache_fallback_daily_counts` (
    `tenant_id` VARCHAR(48) NOT NULL DEFAULT 'local',
    `bucket_date` VARCHAR(48) NOT NULL,
    `kb_id` VARCHAR(128) NOT NULL,
    `mode` VARCHAR(48) NOT NULL DEFAULT 'pre_b_gate',
    `metric_type` VARCHAR(48) NOT NULL,
    `decision_kind` VARCHAR(48) NOT NULL DEFAULT 'unknown',
    `reason_code` VARCHAR(48) NOT NULL,
    `attempt_count` BIGINT NOT NULL DEFAULT 0,
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    CHECK (
                (metric_type IN ('lookup_attempt','candidate_hit') AND reason_code='none' AND decision_kind='unknown')
                OR
                (metric_type='fallback' AND reason_code IN (
                    'missing_dependency_snapshot','knowledge_changed_since_snapshot',
                    'change_seq_unavailable','change_seq_regressed','source_not_fresh'
                ))
            ),
    PRIMARY KEY(tenant_id,bucket_date,kb_id,mode,metric_type,decision_kind,reason_code),
    CHECK(mode IN ('pre_b_gate','observe','enforce')),
    CHECK(metric_type IN ('lookup_attempt','candidate_hit','fallback')),
    CHECK(decision_kind IN ('unknown','soft','hard')),
    CHECK(attempt_count>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `document_index_tasks` (
    `operation_id` VARCHAR(128) NOT NULL PRIMARY KEY,
    `tenant_id` VARCHAR(48) NOT NULL,
    `kb_id` VARCHAR(128) NOT NULL,
    `document_id` VARCHAR(128) NOT NULL,
    `task_generation` BIGINT NOT NULL,
    `anchor_change_revision` BIGINT NOT NULL,
    `hash_rule_version` BIGINT NOT NULL,
    `origin` VARCHAR(128) NOT NULL,
    `source_version` BIGINT NOT NULL,
    `source_classification` VARCHAR(128) NOT NULL,
    `source_content_digest` VARCHAR(128) NOT NULL,
    `source_filename` VARCHAR(255) NOT NULL,
    `source_url` LONGTEXT,
    `previous_index_generation` VARCHAR(128),
    `prev_version_hash` VARCHAR(128) NOT NULL,
    `new_version_hash` VARCHAR(128) NOT NULL,
    `state` VARCHAR(48) NOT NULL DEFAULT 'queued',
    `published_attempt_no` BIGINT,
    `error_code` VARCHAR(128),
    `created_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    CHECK((state='published') = (published_attempt_no IS NOT NULL)),
    CHECK(
        (hash_rule_version=1 AND length(prev_version_hash)=64 AND length(new_version_hash)=64
            AND prev_version_hash NOT REGEXP '[^0-9a-f]' AND new_version_hash NOT REGEXP '[^0-9a-f]')
        OR (hash_rule_version=2 AND length(prev_version_hash)=73 AND length(new_version_hash)=73
            AND substr(prev_version_hash,1,9)='state-v2:' AND substr(new_version_hash,1,9)='state-v2:'
            AND substr(prev_version_hash,10) NOT REGEXP '[^0-9a-f]'
            AND substr(new_version_hash,10) NOT REGEXP '[^0-9a-f]')
    ),
    UNIQUE(tenant_id, document_id, task_generation),
    CHECK(length(operation_id)>0),
    CHECK(tenant_id='local'),
    CHECK(task_generation>0),
    CHECK(anchor_change_revision>0),
    CHECK(hash_rule_version IN (1,2)),
    CHECK(origin IN ('managed','legacy_takeover')),
    CHECK(source_version>0),
    CHECK(source_classification IN ('shared','restricted')),
    CHECK(length(source_content_digest)=64
        AND source_content_digest NOT REGEXP '[^0-9a-f]'),
    CHECK(length(trim(source_filename))>0),
    CHECK(state IN ('queued','running','published','superseded','dead_letter','blocked'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `document_index_attempts` (
    `operation_id` VARCHAR(128) NOT NULL,
    `attempt_no` BIGINT NOT NULL,
    `state` VARCHAR(48) NOT NULL,
    `lease_until` BIGINT,
    `cleanup_lease` VARCHAR(128),
    `cleanup_lease_until` BIGINT,
    `error_code` VARCHAR(128),
    `updated_at` VARCHAR(128) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
    CHECK((cleanup_lease IS NULL) = (cleanup_lease_until IS NULL)),
    CHECK(cleanup_lease IS NULL OR state='cleanup_pending'),
    PRIMARY KEY(operation_id, attempt_no),
    CHECK(attempt_no BETWEEN 1 AND 3),
    CHECK(state IN
        ('preparing','prepared','published','abandoned','retired','cleanup_pending','cleaned'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `index_cutover_state` (
    `singleton` BIGINT PRIMARY KEY,
    `apply_id` VARCHAR(128) NOT NULL,
    `data_dir` LONGTEXT NOT NULL,
    `legacy_processes` LONGTEXT NOT NULL,
    `backup_manifest` VARCHAR(128) NOT NULL,
    `committed_at` VARCHAR(128) NOT NULL,
    CHECK(singleton=1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `vector_sync_failures` (
  `id` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
  `operation` VARCHAR(16) NOT NULL,
  `chunk_id` VARCHAR(512) COLLATE utf8mb4_bin NULL,
  `document_id` VARCHAR(128) COLLATE utf8mb4_bin NULL,
  `kb_id` VARCHAR(128) COLLATE utf8mb4_bin NULL,
  `reason` LONGTEXT NOT NULL,
  `retry_count` BIGINT NOT NULL DEFAULT 0,
  `created_at` VARCHAR(32) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
  `synced_at` VARCHAR(32) NULL,
  CONSTRAINT `vector_sync_operation` CHECK (`operation` IN ('upsert','delete')),
  CONSTRAINT `vector_sync_retries` CHECK (`retry_count`>=0),
  CONSTRAINT `vector_sync_scope` CHECK (`document_id` IS NOT NULL OR `kb_id` IS NOT NULL),
  CONSTRAINT `vector_sync_upsert_scope` CHECK (`operation`<>'upsert' OR (`chunk_id` IS NOT NULL AND `document_id` IS NOT NULL AND `kb_id` IS NOT NULL)),
  KEY `vector_sync_pending` (`synced_at`,`created_at`,`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `vector_retirement_jobs` (
  `id` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
  `request_key` VARCHAR(255) COLLATE utf8mb4_bin NOT NULL UNIQUE,
  `document_id` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
  `kb_id` VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
  `kind` VARCHAR(16) NOT NULL,
  `operation_id` VARCHAR(128) COLLATE utf8mb4_bin NULL,
  `attempt_no` BIGINT NULL,
  `backends` LONGTEXT NOT NULL,
  `retry_count` BIGINT NOT NULL DEFAULT 0,
  `error` LONGTEXT NULL,
  `created_at` VARCHAR(32) NOT NULL DEFAULT (CONCAT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%dT%H:%i:%s.'),LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%f'),3),'Z')),
  `finished_at` VARCHAR(32) NULL,
  CONSTRAINT `vector_retirement_kind` CHECK (`kind` IN ('retire','discard')),
  KEY `vector_retirement_pending` (`finished_at`,`created_at`,`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE `rag_write_guard` (`id` INTEGER NOT NULL PRIMARY KEY) ENGINE=InnoDB;

CREATE INDEX documents_kb ON documents(kb_id, status);

CREATE INDEX conversations_owner ON conversations(user_id, kb_id);

CREATE INDEX messages_history ON messages(conversation_id, id);

CREATE INDEX chunks_document ON document_chunks(document_id, version);

CREATE INDEX citation_checks_message ON citation_checks(conversation_id, message_id);

CREATE INDEX confidence_events_time ON confidence_events(created_at);

CREATE INDEX review_tickets_repeat ON review_tickets(owner_id,department_key);

CREATE INDEX review_tickets_conversation ON review_tickets(conversation_id);

CREATE INDEX review_tickets_status ON review_tickets(status, created_at);

CREATE UNIQUE INDEX review_tickets_answer ON review_tickets(conversation_id, answer_message_id);

CREATE INDEX review_tickets_department ON review_tickets(department, status, created_at);

CREATE INDEX knowledge_gaps_status ON knowledge_gaps(status, domain);

CREATE INDEX gap_occurrences_group ON gap_occurrences(gap_id, last_seen);

CREATE INDEX badcases_status ON badcases(status,cause);

CREATE INDEX semantic_cache_namespace ON semantic_cache_entries(namespace,created_at DESC);

CREATE INDEX semantic_cache_expiry ON semantic_cache_entries(expires_at);

CREATE INDEX semantic_cache_kb
           ON semantic_cache_entries(tenant_id, kb_id);

CREATE INDEX knowledge_changes_queue
           ON knowledge_changes(status, created_at);

CREATE INDEX knowledge_changes_kb
           ON knowledge_changes(tenant_id, kb_id, change_seq);

CREATE INDEX answer_dependencies_source
           ON answer_dependencies(tenant_id, document_id, version);

CREATE INDEX answer_freshness_status
           ON answer_freshness(tenant_id, status, updated_at);

CREATE INDEX freshness_review_tasks_queue
           ON freshness_review_tasks(status, created_at);

CREATE INDEX freshness_review_task_items_task
           ON freshness_review_task_items(task_id, answer_message_id);

CREATE INDEX cache_fallback_daily_expiry
        ON cache_fallback_daily_counts(bucket_date);

CREATE INDEX cache_fallback_daily_kb_date
        ON cache_fallback_daily_counts(tenant_id,kb_id,bucket_date,mode);

CREATE INDEX audit_protocol_attempts ON audit_events(target,id DESC);

CREATE INDEX document_index_task_queue
        ON document_index_tasks(state, created_at, operation_id);

CREATE INDEX document_index_attempt_cleanup
        ON document_index_attempts(state, updated_at, operation_id, attempt_no);

CREATE INDEX documents_delete_queue ON documents(id);

ALTER TABLE `documents` ADD CONSTRAINT `fk_documents_0` FOREIGN KEY (`kb_id`) REFERENCES `knowledge_bases` (`id`) ON DELETE CASCADE;

ALTER TABLE `conversations` ADD CONSTRAINT `fk_conversations_0` FOREIGN KEY (`kb_id`) REFERENCES `knowledge_bases` (`id`) ON DELETE CASCADE;

ALTER TABLE `conversations` ADD CONSTRAINT `fk_conversations_1` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `messages` ADD CONSTRAINT `fk_messages_0` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `document_chunks` ADD CONSTRAINT `fk_document_chunks_0` FOREIGN KEY (`document_id`) REFERENCES `documents` (`id`) ON DELETE CASCADE;

ALTER TABLE `review_tickets` ADD CONSTRAINT `fk_review_tickets_0` FOREIGN KEY (`owner_id`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `review_tickets` ADD CONSTRAINT `fk_review_tickets_1` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `review_tickets` ADD CONSTRAINT `fk_review_tickets_2` FOREIGN KEY (`event_id`) REFERENCES `confidence_events` (`id`) ON DELETE NO ACTION;

ALTER TABLE `answer_feedback` ADD CONSTRAINT `fk_answer_feedback_0` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `answer_feedback` ADD CONSTRAINT `fk_answer_feedback_1` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `answer_feedback` ADD CONSTRAINT `fk_answer_feedback_2` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `gap_occurrences` ADD CONSTRAINT `fk_gap_occurrences_0` FOREIGN KEY (`gap_id`) REFERENCES `knowledge_gaps` (`id`) ON DELETE NO ACTION;

ALTER TABLE `gap_occurrences` ADD CONSTRAINT `fk_gap_occurrences_1` FOREIGN KEY (`question_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `gap_occurrences` ADD CONSTRAINT `fk_gap_occurrences_2` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `gap_occurrences` ADD CONSTRAINT `fk_gap_occurrences_3` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `retrieval_traces` ADD CONSTRAINT `fk_retrieval_traces_0` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `retrieval_traces` ADD CONSTRAINT `fk_retrieval_traces_1` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `feedback_revisions` ADD CONSTRAINT `fk_feedback_revisions_0` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `feedback_revisions` ADD CONSTRAINT `fk_feedback_revisions_1` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `feedback_revisions` ADD CONSTRAINT `fk_feedback_revisions_2` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `badcases` ADD CONSTRAINT `fk_badcases_0` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `badcases` ADD CONSTRAINT `fk_badcases_1` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `evaluation_samples` ADD CONSTRAINT `fk_evaluation_samples_0` FOREIGN KEY (`correction_id`) REFERENCES `feedback_revisions` (`id`) ON DELETE CASCADE;

ALTER TABLE `evaluation_samples` ADD CONSTRAINT `fk_evaluation_samples_1` FOREIGN KEY (`badcase_id`) REFERENCES `badcases` (`id`) ON DELETE CASCADE;

ALTER TABLE `cache_events` ADD CONSTRAINT `fk_cache_events_0` FOREIGN KEY (`message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `cache_events` ADD CONSTRAINT `fk_cache_events_1` FOREIGN KEY (`conversation_id`) REFERENCES `conversations` (`id`) ON DELETE CASCADE;

ALTER TABLE `answer_dependencies` ADD CONSTRAINT `fk_answer_dependencies_0` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `answer_freshness` ADD CONSTRAINT `fk_answer_freshness_0` FOREIGN KEY (`change_id`) REFERENCES `knowledge_changes` (`id`) ON DELETE NO ACTION;

ALTER TABLE `answer_freshness` ADD CONSTRAINT `fk_answer_freshness_1` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `freshness_review_tasks` ADD CONSTRAINT `fk_freshness_review_tasks_0` FOREIGN KEY (`event_id`,`tenant_id`,`kb_id`) REFERENCES `knowledge_changes` (`id`,`tenant_id`,`kb_id`) ON DELETE NO ACTION;

ALTER TABLE `freshness_review_tasks` ADD CONSTRAINT `fk_freshness_review_tasks_1` FOREIGN KEY (`reviewed_by`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `freshness_review_task_items` ADD CONSTRAINT `fk_freshness_review_task_items_0` FOREIGN KEY (`task_id`,`event_id`,`tenant_id`,`kb_id`) REFERENCES `freshness_review_tasks` (`id`,`event_id`,`tenant_id`,`kb_id`) ON DELETE CASCADE;

ALTER TABLE `freshness_review_task_items` ADD CONSTRAINT `fk_freshness_review_task_items_1` FOREIGN KEY (`owner_id`) REFERENCES `users` (`id`) ON DELETE NO ACTION;

ALTER TABLE `freshness_review_task_items` ADD CONSTRAINT `fk_freshness_review_task_items_2` FOREIGN KEY (`answer_message_id`) REFERENCES `messages` (`id`) ON DELETE CASCADE;

ALTER TABLE `document_version_chunks` ADD CONSTRAINT `fk_document_version_chunks_0` FOREIGN KEY (`version_id`) REFERENCES `document_versions` (`id`) ON DELETE CASCADE;

ALTER TABLE `document_index_tasks` ADD CONSTRAINT `fk_document_index_tasks_0` FOREIGN KEY (`operation_id`,`published_attempt_no`) REFERENCES `document_index_attempts` (`operation_id`,`attempt_no`) ON DELETE NO ACTION;

ALTER TABLE `document_index_attempts` ADD CONSTRAINT `fk_document_index_attempts_0` FOREIGN KEY (`operation_id`) REFERENCES `document_index_tasks` (`operation_id`) ON DELETE NO ACTION;


CREATE INDEX knowledge_bases_visibility ON knowledge_bases(visibility,department,deleting);

CREATE TABLE environment_devices (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    name VARCHAR(80) NOT NULL,
    location VARCHAR(120) NOT NULL,
    mode VARCHAR(12) NOT NULL,
    secret_hash VARCHAR(64),
    kb_id VARCHAR(128),
    temperature_limit DOUBLE NOT NULL,
    humidity_limit DOUBLE NOT NULL,
    hold_seconds INTEGER NOT NULL,
    temperature_since DOUBLE,
    humidity_since DOUBLE,
    last_seen DOUBLE,
    last_cleanup DOUBLE,
    tenant_id VARCHAR(128) NOT NULL DEFAULT 'local',
    enabled INTEGER NOT NULL DEFAULT 1,
    credential_account_id BIGINT,
    credential_account_version BIGINT,
    key_expires_at DOUBLE,
    secret_ciphertext VARCHAR(256)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_readings (
    device_id VARCHAR(32) NOT NULL,
    received_at DOUBLE NOT NULL,
    temperature DOUBLE NOT NULL,
    humidity DOUBLE NOT NULL,
    PRIMARY KEY (device_id, received_at),
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_alarms (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    device_id VARCHAR(32) NOT NULL,
    metric VARCHAR(16) NOT NULL,
    opened_at DOUBLE NOT NULL,
    recovered_at DOUBLE,
    reading DOUBLE NOT NULL,
    threshold_value DOUBLE NOT NULL,
    location VARCHAR(120) NOT NULL,
    device_name VARCHAR(80) NOT NULL,
    resolved_at DOUBLE,
    resolved_by VARCHAR(255),
    resolution VARCHAR(500),
    KEY environment_alarm_history (device_id, opened_at),
    KEY environment_alarm_open (device_id, recovered_at),
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_temperature_rules (
    device_id VARCHAR(32) NOT NULL PRIMARY KEY,
    rule_snapshot TEXT NOT NULL,
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_temperature_alarm_rules (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    rule_snapshot TEXT NOT NULL,
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_notice_settings (
    device_id VARCHAR(32) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    recipient_email VARCHAR(254),
    reminder_seconds INTEGER,
    FOREIGN KEY (device_id) REFERENCES environment_devices(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_alarm_owners (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    owner_id BIGINT NOT NULL,
    recipient_email VARCHAR(254),
    reminder_at DOUBLE,
    KEY environment_notice_owner (owner_id),
    KEY environment_notice_reminder (reminder_at),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_notices (
    alarm_id VARCHAR(32) NOT NULL,
    kind VARCHAR(12) NOT NULL,
    created_at DOUBLE NOT NULL,
    read_at DOUBLE,
    email_state VARCHAR(12) NOT NULL,
    email_attempts INTEGER NOT NULL DEFAULT 0,
    email_due_at DOUBLE,
    PRIMARY KEY (alarm_id, kind),
    KEY environment_notice_email (email_state, email_due_at),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarm_owners(alarm_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_notice_reads (
    alarm_id VARCHAR(32) NOT NULL, kind VARCHAR(12) NOT NULL, user_id BIGINT NOT NULL,
    read_at DOUBLE NOT NULL,
    PRIMARY KEY (alarm_id,kind,user_id),
    FOREIGN KEY (alarm_id,kind) REFERENCES environment_notices(alarm_id,kind) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_alarm_review_scopes (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    kb_id VARCHAR(128),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_alarm_workflows (
    alarm_id VARCHAR(32) NOT NULL PRIMARY KEY,
    state VARCHAR(24) NOT NULL,
    revision INTEGER NOT NULL,
    updated_at DOUBLE NOT NULL,
    deadline_at DOUBLE,
    submitted_by_id BIGINT,
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE environment_alarm_workflow_events (
    id VARCHAR(32) NOT NULL PRIMARY KEY,
    alarm_id VARCHAR(32) NOT NULL,
    revision INTEGER NOT NULL,
    action VARCHAR(20) NOT NULL,
    actor VARCHAR(255) NOT NULL,
    owner VARCHAR(255),
    note VARCHAR(500),
    cause VARCHAR(300),
    measured_value DOUBLE,
    measured_at DOUBLE,
    happened_at DOUBLE NOT NULL,
    UNIQUE (alarm_id, revision),
    FOREIGN KEY (alarm_id) REFERENCES environment_alarms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_request_nonces (
        tenant_id VARCHAR(128) NOT NULL, device_id VARCHAR(32) NOT NULL,
        nonce VARCHAR(64) NOT NULL, expires_at DOUBLE NOT NULL,
        PRIMARY KEY(tenant_id,device_id,nonce)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE environment_rate_buckets (
        id VARCHAR(64) NOT NULL PRIMARY KEY, tenant_id VARCHAR(128) NOT NULL,
        window_start DOUBLE NOT NULL, requests INTEGER NOT NULL, expires_at DOUBLE NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE closure_reviews (
    kind VARCHAR(16) NOT NULL, source_id VARCHAR(64) NOT NULL,
    source_chunk_id VARCHAR(128), source_version BIGINT, source_excerpt LONGTEXT, source_recheck INTEGER NOT NULL DEFAULT 0,
    archive_note VARCHAR(1000), suggestion VARCHAR(16), outcome VARCHAR(16), note VARCHAR(1000) NOT NULL,
    document_id VARCHAR(64), reviewer VARCHAR(255) NOT NULL, reviewed_at VARCHAR(40) NOT NULL,
    PRIMARY KEY(kind,source_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE closure_alerts (
    kind VARCHAR(32) NOT NULL, source_id VARCHAR(128) NOT NULL,
    stage VARCHAR(32) NOT NULL, due VARCHAR(40) NOT NULL, recipient VARCHAR(255) NOT NULL,
    level VARCHAR(16) NOT NULL, created_at VARCHAR(40) NOT NULL,
    PRIMARY KEY(kind,source_id,stage,due,recipient,level)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE evaluation_retries (
    sample_id VARCHAR(64) PRIMARY KEY, revision INTEGER NOT NULL,
        attempts INTEGER NOT NULL, retry_due DOUBLE NOT NULL, lease_until DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE quality_weekly_reports (
    week_start VARCHAR(10) PRIMARY KEY, generated_at VARCHAR(40) NOT NULL, report LONGTEXT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE evaluation_initial_failures (
    sample_id VARCHAR(128) PRIMARY KEY, attempts INTEGER NOT NULL,
        first_failed DOUBLE NOT NULL, FOREIGN KEY(sample_id) REFERENCES evaluation_samples(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE evaluation_edition_tasks (
    sample_id VARCHAR(128) PRIMARY KEY, signature VARCHAR(64) NOT NULL,
        started_at DOUBLE NOT NULL, FOREIGN KEY(sample_id) REFERENCES evaluation_samples(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE evaluation_remediations (
    sample_id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(64) NOT NULL,
        source_run VARCHAR(64) NOT NULL, test_run VARCHAR(64), stage VARCHAR(20) NOT NULL,
        owner_id BIGINT, submitted_by BIGINT, revision INTEGER NOT NULL, updated_at VARCHAR(40) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE evaluation_remediation_events (
    sample_id VARCHAR(64) NOT NULL, revision INTEGER NOT NULL,
        stage VARCHAR(20) NOT NULL, actor VARCHAR(255) NOT NULL, note VARCHAR(1500) NOT NULL,
        run_id VARCHAR(64), created_at VARCHAR(40) NOT NULL, PRIMARY KEY(sample_id,revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;


CREATE TABLE `ontology_drafts` (
    id VARCHAR(32) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL, document_id VARCHAR(128) NOT NULL,
    version BIGINT NOT NULL, actor_id BIGINT NOT NULL, token_version BIGINT NOT NULL,
    state VARCHAR(16) NOT NULL, result LONGTEXT, updated_at VARCHAR(48) NOT NULL,
    UNIQUE(document_id,version), INDEX ontology_draft_queue(state,updated_at),
    FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_processes` (
    document_id VARCHAR(128) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL,
    version BIGINT NOT NULL, stamp VARCHAR(64) NOT NULL, definition LONGTEXT NOT NULL,
    INDEX ontology_process_space(kb_id),
    FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE,
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_models` (
    kb_id VARCHAR(128) PRIMARY KEY, revision BIGINT NOT NULL, definition LONGTEXT NOT NULL,
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_versions` (
    kb_id VARCHAR(128) NOT NULL, revision BIGINT NOT NULL, definition LONGTEXT NOT NULL, origins LONGTEXT NOT NULL,
    actor VARCHAR(255) NOT NULL, created_at VARCHAR(48) NOT NULL, restored_from BIGINT,
    PRIMARY KEY(kb_id,revision), FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_rechecks` (
    kb_id VARCHAR(128) PRIMARY KEY, fingerprint VARCHAR(64) NOT NULL, checked_at VARCHAR(48) NOT NULL,
    report LONGTEXT NOT NULL, FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_evaluations` (
    id VARCHAR(32) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL, suite_hash VARCHAR(64) NOT NULL,
    revision BIGINT NOT NULL, created_at VARCHAR(48) NOT NULL, summary LONGTEXT NOT NULL, report LONGTEXT NOT NULL,
    INDEX ontology_eval_history(kb_id,created_at),
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_passages` (
    chunk_id VARCHAR(128) PRIMARY KEY, digest VARCHAR(128) NOT NULL, extractor BIGINT NOT NULL,
    FOREIGN KEY(chunk_id) REFERENCES document_chunks(chunk_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_links` (
    id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL, chunk_id VARCHAR(128),
    subject LONGTEXT NOT NULL, subject_key LONGTEXT NOT NULL, predicate VARCHAR(128) NOT NULL,
    target LONGTEXT NOT NULL, target_key LONGTEXT NOT NULL, details LONGTEXT NOT NULL,
    origin VARCHAR(16) NOT NULL CHECK(origin IN ('manual','document','retention')),
    INDEX ontology_subject(kb_id,subject_key(128)), INDEX ontology_target(kb_id,target_key(128)),
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE,
    FOREIGN KEY(chunk_id) REFERENCES ontology_passages(chunk_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `ontology_tasks` (
    id VARCHAR(64) PRIMARY KEY, kb_id VARCHAR(128) NOT NULL, document_id VARCHAR(128) NOT NULL,
    version BIGINT NOT NULL, department VARCHAR(128) NOT NULL, state VARCHAR(16) NOT NULL,
    revision BIGINT NOT NULL, snapshot LONGTEXT NOT NULL, history LONGTEXT NOT NULL, updated_at VARCHAR(48) NOT NULL,
    INDEX ontology_queue(kb_id,department,updated_at),
    CHECK(state IN ('assigned','submitted','returned','closed','cancelled')),
    FOREIGN KEY(kb_id) REFERENCES knowledge_bases(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `publication_tasks` (
    id VARCHAR(64) PRIMARY KEY, document_id VARCHAR(128) NOT NULL, version BIGINT NOT NULL,
    gap_id VARCHAR(128) NOT NULL, question_id BIGINT NOT NULL, department VARCHAR(128) NOT NULL,
    reason VARCHAR(32) NOT NULL, created_at DOUBLE NOT NULL, reviewed_by VARCHAR(255), reviewed_at DOUBLE,
    INDEX publication_tasks_open(department,reviewed_at),
    FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE `org_departments` (
    id VARCHAR(32) PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE, parent_id VARCHAR(32),
    hours INTEGER NOT NULL DEFAULT 24
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE `org_grants` (
    id VARCHAR(32) PRIMARY KEY, department VARCHAR(128) NOT NULL, issuer BIGINT NOT NULL,
    delegate_id BIGINT NOT NULL, duty VARCHAR(24) NOT NULL, expires DOUBLE NOT NULL,
    UNIQUE(department,delegate_id,duty)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE `org_requests` (
    id VARCHAR(32) PRIMARY KEY, kind VARCHAR(24) NOT NULL, department VARCHAR(128) NOT NULL,
    author BIGINT NOT NULL, title VARCHAR(180) NOT NULL, details LONGTEXT NOT NULL,
    peer VARCHAR(128), handoff VARCHAR(500), executor BIGINT, kb_id VARCHAR(128),
    proposal LONGTEXT, attachment LONGBLOB, stage VARCHAR(24) NOT NULL,
    revision BIGINT NOT NULL, history LONGTEXT NOT NULL, updated_at DOUBLE NOT NULL,
    due DOUBLE, escalated INTEGER NOT NULL DEFAULT 0,
    INDEX org_pending(stage,due),
    INDEX org_department_due(department,due),
    INDEX org_peer_due(peer,stage,due),
    INDEX org_platform_due(escalated,due),
    INDEX org_due(due)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE `org_evaluations` (
    evaluation_id VARCHAR(32) PRIMARY KEY, department VARCHAR(128) NOT NULL,
    FOREIGN KEY(evaluation_id) REFERENCES ontology_evaluations(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE `org_devices` (
    device_id VARCHAR(128) PRIMARY KEY, department VARCHAR(128) NOT NULL, backup_id BIGINT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE `org_alerts` (
    kind VARCHAR(24) NOT NULL, item_id VARCHAR(128) NOT NULL, revision BIGINT NOT NULL,
    department VARCHAR(128) NOT NULL, tier INTEGER NOT NULL, created_at DOUBLE NOT NULL,
    PRIMARY KEY(kind,item_id,revision,tier)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
