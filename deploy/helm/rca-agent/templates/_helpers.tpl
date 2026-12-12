{{- define "rca.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "rca.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "rca.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: {{ include "rca.name" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}

{{/* Selector labels of one component: (dict "ctx" $ "component" "api") */}}
{{- define "rca.selector" -}}
app.kubernetes.io/name: {{ include "rca.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{- define "rca.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{- define "rca.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}{{ default (include "rca.fullname" .) .Values.serviceAccount.name }}{{ else }}{{ default "default" .Values.serviceAccount.name }}{{ end }}
{{- end }}

{{- define "rca.secretName" -}}
{{- default (printf "%s-secrets" (include "rca.fullname" .)) .Values.existingSecret }}
{{- end }}

{{/* Locked-down container: non-root, read-only root filesystem, no capabilities. */}}
{{- define "rca.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
runAsNonRoot: true
capabilities:
  drop: ["ALL"]
{{- end }}

{{- define "rca.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/* Env shared by the API, the worker and their migration init containers. */}}
{{- define "rca.env" -}}
- name: K8S_NAMESPACE
  value: {{ .Values.watch.namespace | quote }}
{{- if .Values.postgresql.enabled }}
- name: POSTGRES_PASSWORD
  valueFrom: {secretKeyRef: {name: {{ include "rca.fullname" . }}-internal, key: postgres-password}}
- name: DATABASE_URL
  value: "postgresql+asyncpg://{{ .Values.postgresql.user }}:$(POSTGRES_PASSWORD)@{{ include "rca.fullname" . }}-postgresql:5432/{{ .Values.postgresql.database }}"
{{- end }}
{{- if .Values.redis.enabled }}
- name: REDIS_PASSWORD
  valueFrom: {secretKeyRef: {name: {{ include "rca.fullname" . }}-internal, key: redis-password}}
- name: REDIS_URL
  value: "redis://:$(REDIS_PASSWORD)@{{ include "rca.fullname" . }}-redis:6379/0"
{{- end }}
{{- if .Values.neo4j.enabled }}
- name: NEO4J_URL
  value: "bolt://{{ include "rca.fullname" . }}-neo4j:7687"
- name: NEO4J_USER
  value: neo4j
- name: NEO4J_PASSWORD
  valueFrom: {secretKeyRef: {name: {{ include "rca.fullname" . }}-internal, key: neo4j-password}}
{{- end }}
{{- end }}

{{- define "rca.envFrom" -}}
- configMapRef: {name: {{ include "rca.fullname" . }}-config}
- secretRef: {name: {{ include "rca.secretName" . }}}
{{- end }}

{{/* Runs `alembic upgrade head` before the app starts. Safe in every pod at once (migrations/env.py
takes a Postgres advisory lock); it waits for the database by retrying. */}}
{{- define "rca.migrateContainer" -}}
- name: migrate
  image: {{ include "rca.image" . }}
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  command: ["sh", "-c", "for i in $(seq 60); do alembic upgrade head && exit 0; echo 'database not ready, retrying'; sleep 5; done; exit 1"]
  env: {{- include "rca.env" . | nindent 4 }}
  envFrom: {{- include "rca.envFrom" . | nindent 4 }}
  securityContext: {{- include "rca.containerSecurity" . | nindent 4 }}
  volumeMounts:
    - {name: tmp, mountPath: /tmp}
  resources:
    requests: {cpu: 50m, memory: 256Mi}
    limits: {memory: 512Mi}
{{- end }}

{{- define "rca.storageClass" -}}
{{- if . }}
storageClassName: {{ . | quote }}
{{- end }}
{{- end }}
