-- Migration: Settlement + AdminAlert tables for Phase 2 Sprint 3.
-- Date: 2026-12-08
-- Description: Payout cycle ledger + generic ops alert queue.
--              SQLAlchemy `db.create_all()` picks these up on fresh DBs;
--              on existing deploys use this SQL or `init_db.migrate_settlement_tables()`.

CREATE TABLE IF NOT EXISTS settlements (
    settlement_id         INT AUTO_INCREMENT PRIMARY KEY,
    merchant_id           INT NOT NULL,
    cycle_date            DATE NOT NULL,
    gross_collected       DECIMAL(14,2) NOT NULL DEFAULT 0.00,
    commission            DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    gst_on_fee            DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    tcs                   DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    tds                   DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    shipping_deducted     DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    carry_forward_prev    DECIMAL(14,2) NOT NULL DEFAULT 0.00,
    net_payable           DECIMAL(14,2) NOT NULL DEFAULT 0.00,
    status                VARCHAR(16)  NOT NULL DEFAULT 'pending',
    released_at           DATETIME     NULL,
    released_by_user_id   INT          NULL,
    bank_reference        VARCHAR(100) NULL,
    notes                 TEXT         NULL,
    created_at            DATETIME     NOT NULL,
    updated_at            DATETIME     NOT NULL,
    CONSTRAINT fk_settlement_merchant FOREIGN KEY (merchant_id)
        REFERENCES merchant_profiles(id) ON DELETE RESTRICT,
    CONSTRAINT fk_settlement_released_by FOREIGN KEY (released_by_user_id)
        REFERENCES users(id) ON DELETE SET NULL,
    CONSTRAINT uq_settlement_merchant_cycle UNIQUE (merchant_id, cycle_date)
);

CREATE INDEX idx_settlement_status ON settlements (status);
CREATE INDEX idx_settlement_cycle_date ON settlements (cycle_date);

CREATE TABLE IF NOT EXISTS settlement_orders (
    settlement_order_id   INT AUTO_INCREMENT PRIMARY KEY,
    settlement_id         INT NOT NULL,
    order_id              VARCHAR(50) NOT NULL,
    merchant_id           INT NOT NULL,
    invoice_id            INT NULL,
    delivered_at          DATETIME NULL,
    payment_method        VARCHAR(32) NULL,
    gross_amount          DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    commission_pct        DECIMAL(5,2)  NOT NULL DEFAULT 0.00,
    commission_amount     DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    gst_on_fee            DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    tcs                   DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    tds                   DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    net_payable           DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    created_at            DATETIME NOT NULL,
    CONSTRAINT fk_settlement_order_settlement FOREIGN KEY (settlement_id)
        REFERENCES settlements(settlement_id) ON DELETE CASCADE,
    CONSTRAINT fk_settlement_order_order FOREIGN KEY (order_id)
        REFERENCES orders(order_id) ON DELETE RESTRICT,
    CONSTRAINT fk_settlement_order_merchant FOREIGN KEY (merchant_id)
        REFERENCES merchant_profiles(id) ON DELETE RESTRICT,
    CONSTRAINT fk_settlement_order_invoice FOREIGN KEY (invoice_id)
        REFERENCES invoices(invoice_id) ON DELETE SET NULL,
    CONSTRAINT uq_settlement_order_merchant UNIQUE (order_id, merchant_id)
);

CREATE INDEX idx_settlement_order_merchant ON settlement_orders (merchant_id);

CREATE TABLE IF NOT EXISTS settlement_adjustments (
    adjustment_id            INT AUTO_INCREMENT PRIMARY KEY,
    merchant_id              INT NOT NULL,
    amount                   DECIMAL(14,2) NOT NULL,
    reason_code              VARCHAR(32) NOT NULL,
    description              TEXT NOT NULL,
    applied_to_settlement_id INT NULL,
    created_by_user_id       INT NULL,
    created_at               DATETIME NOT NULL,
    CONSTRAINT fk_adj_merchant FOREIGN KEY (merchant_id)
        REFERENCES merchant_profiles(id) ON DELETE RESTRICT,
    CONSTRAINT fk_adj_settlement FOREIGN KEY (applied_to_settlement_id)
        REFERENCES settlements(settlement_id) ON DELETE SET NULL,
    CONSTRAINT fk_adj_user FOREIGN KEY (created_by_user_id)
        REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX idx_adj_merchant ON settlement_adjustments (merchant_id);
CREATE INDEX idx_adj_applied ON settlement_adjustments (applied_to_settlement_id);

CREATE TABLE IF NOT EXISTS admin_alerts (
    alert_id              INT AUTO_INCREMENT PRIMARY KEY,
    severity              VARCHAR(16)  NOT NULL DEFAULT 'warning',
    alert_type            VARCHAR(64)  NOT NULL,
    subject               VARCHAR(255) NOT NULL,
    message               TEXT NOT NULL,
    related_entity_type   VARCHAR(64) NULL,
    related_entity_id     VARCHAR(64) NULL,
    resolved              BOOLEAN NOT NULL DEFAULT 0,
    resolved_at           DATETIME NULL,
    resolved_by_user_id   INT NULL,
    resolution_notes      TEXT NULL,
    created_at            DATETIME NOT NULL,
    updated_at            DATETIME NOT NULL,
    CONSTRAINT fk_admin_alert_resolver FOREIGN KEY (resolved_by_user_id)
        REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX idx_admin_alert_type ON admin_alerts (alert_type);
CREATE INDEX idx_admin_alert_severity ON admin_alerts (severity);
CREATE INDEX idx_admin_alert_resolved ON admin_alerts (resolved);
