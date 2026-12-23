# 第一階段：建置 Vue 前端
FROM node:20-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# 第二階段：Python 後端（跟 stocksell 一樣用 3.9）
FROM python:3.9-slim
ENV TZ=Asia/Taipei PYTHONUNBUFFERED=1
WORKDIR /app/backend
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/ ./
COPY config/ /app/config/
COPY --from=web /web/dist /app/frontend/dist
EXPOSE 8100
CMD ["python", "-m", "app", "run"]
