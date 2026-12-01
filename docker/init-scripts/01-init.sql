-- =============================================================================
-- Wisdoverse Cell - Database Initialization
-- =============================================================================
-- This script runs on first container startup when postgres_data volume is empty.
-- =============================================================================

-- Enable extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";  -- For fuzzy text search

-- The configured bootstrap login owns the application schema.
CREATE SCHEMA IF NOT EXISTS wisdoverse_cell AUTHORIZATION CURRENT_USER;

-- Log initialization
DO $$
BEGIN
    RAISE NOTICE 'Wisdoverse Cell database initialized at %', NOW();
END $$;
