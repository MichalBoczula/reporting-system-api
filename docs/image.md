# API image

CI validates the v1 contract, tests the HTTP routes, builds the wheel and checks that the container can load every API route and its ASGI server. A push to main publishes the tested image to GHCR by commit and records the image digest for Terraform. The image listens on port 8080. See the README for the required environment, database and managed identity permissions.
