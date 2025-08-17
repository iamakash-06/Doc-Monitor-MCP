#!/bin/bash
# Database Migration Script for Doc-Monitor-MCP

set -e

echo "🚀 Running database migrations..."

# Load environment variables if not already loaded
if [ -z "$DB_PASSWORD" ]; then
    source .env 2>/dev/null || echo "⚠️  No .env file found"
fi

# Ensure Flyway environment variables are set
export FLYWAY_URL="jdbc:postgresql://${DB_HOST:-localhost}:${DB_PORT:-5433}/${DB_NAME:-postgres}"
export FLYWAY_USER="${DB_USER:-postgres}"
export FLYWAY_PASSWORD="${DB_PASSWORD:-postgres}"

# Run Flyway migration
if command -v flyway &> /dev/null; then
    flyway -configFiles=db/flyway.conf migrate
elif [ -f "tools/flyway/flyway" ]; then
    tools/flyway/flyway -configFiles=db/flyway.conf migrate
else
    echo "❌ Flyway not found. Please install Flyway first."
    exit 1
fi

echo "✅ Database migration completed!"