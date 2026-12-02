{{/* Chart name */}}
{{- define "flowjet.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully qualified resource name */}}
{{- define "flowjet.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{/* Common labels */}}
{{- define "flowjet.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "flowjet.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selector labels */}}
{{- define "flowjet.selectorLabels" -}}
app.kubernetes.io/name: {{ include "flowjet.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Secret name used by all workloads */}}
{{- define "flowjet.secretName" -}}
{{- default (printf "%s-secrets" (include "flowjet.fullname" .)) .Values.existingSecret -}}
{{- end -}}

{{/* Image pull policy */}}
{{- define "flowjet.imagePullPolicy" -}}
{{- default "IfNotPresent" .Values.imagePullPolicy -}}
{{- end -}}
