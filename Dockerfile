FROM python:3.14-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src/ src/
RUN python -m pip wheel --no-deps --wheel-dir /wheels .

FROM python:3.14-slim
COPY --from=build /wheels /wheels
RUN python -m pip install --no-deps /wheels/*.whl && rm -r /wheels
USER 65532:65532
CMD ["python", "-m", "pip", "show", "reporting-system-api"]
