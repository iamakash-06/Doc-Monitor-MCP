#!/bin/bash
set -e

echo "🚀 Setting up Doc-Monitor-MCP database..."

# Create .env file if it doesn't exist
if [ ! -f .env ]; then
    echo "Creating default .env file..."
    cat > .env << EOL
DB_NAME=postgres
DB_USER=postgres
DB_PASSWORD=postgres
DB_HOST=localhost
DB_PORT=5433
EOL
fi

# Load environment variables
set -a
source .env
set +a

# Start PostgreSQL container
echo "Starting PostgreSQL container..."
docker-compose down -v 2>/dev/null || true  # Clean up any existing containers
docker-compose up -d postgres

# Wait for PostgreSQL to be ready
echo "Waiting for PostgreSQL to be ready..."
until docker-compose exec -T postgres pg_isready -U "${DB_USER:-postgres}" -h localhost -p 5432; do
    echo "PostgreSQL is unavailable - sleeping"
    sleep 1
done

# Run migrations
echo "Running database migrations..."
export FLYWAY_URL="jdbc:postgresql://${DB_HOST:-localhost}:${DB_PORT:-5433}/${DB_NAME:-postgres}"
export FLYWAY_USER="${DB_USER:-postgres}"
export FLYWAY_PASSWORD="${DB_PASSWORD:-postgres}"

bash db/scripts/migrate.sh

# Install Python dependencies
echo "Installing Python dependencies..."
if command -v pip &> /dev/null; then
    pip install -e .
else
    python3 -m pip install -e .
fi

echo "✅ Setup completed!"
echo "PostgreSQL is running at localhost:${DB_PORT:-5433}"
echo "Database: ${DB_NAME:-postgres}"
echo "User: ${DB_USER:-postgres}"