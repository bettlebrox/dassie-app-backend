# One image for every Dassie Lambda; each function sets its handler as the command.
# Built by CDK from the repository root, with everything but dassie/ excluded.
ARG BASE_IMAGE=public.ecr.aws/lambda/python:3.12
FROM ${BASE_IMAGE}

COPY dassie/requirements.txt ${LAMBDA_TASK_ROOT}/requirements.txt
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

COPY dassie ${LAMBDA_TASK_ROOT}/dassie
RUN rm -rf ${LAMBDA_TASK_ROOT}/dassie/tests

CMD ["dassie.handlers.get_articles"]
