# Build and release

CI builds the image and smoke-tests it on every PR. A push to main publishes the tested local image to GHCR using its commit SHA. The image-reference artifact records the registry digest and source commit for Terraform promotion.

This is a package runtime image. Its default command reports the installed distribution. The service or worker entrypoint and readiness probe belong to the implementation ticket. Use the baseline image for build verification only.
