{{- define "registrar.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "registrar.labels" -}}
{{ include "registrar.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
{{- end }}

{{- define "registrar.image" -}}
{{- $repo := required "image.repository is required" .Values.image.repository -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" $repo .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" $repo (default .Chart.AppVersion .Values.image.tag | toString) -}}
{{- end -}}
{{- end }}

{{/* Fails the render on values that would make every registration fail at run time. */}}
{{- define "registrar.validate" -}}
{{- if not (regexMatch "^[1-9][0-9]*[hms]$" (toString .Values.tokenDuration)) -}}
{{- fail (printf "tokenDuration %v: write it in hours, minutes or seconds, such as 168h. kubectl knows no days." .Values.tokenDuration) -}}
{{- end -}}
{{- $role := .Values.guest.clusterRole -}}
{{- if and .Values.guest.rules (or (eq $role "cluster-admin") (hasPrefix "system:" $role)) -}}
{{- fail (printf "guest.rules would rewrite the built-in ClusterRole %q in every hosted cluster: name a ClusterRole of your own in guest.clusterRole." $role) -}}
{{- end -}}
{{- range $k, $_ := .Values.secretLabels -}}
{{- if has $k (list "apps.open-cluster-management.io/acm-cluster" "argocd.argoproj.io/secret-type" "app.kubernetes.io/managed-by") -}}
{{- fail (printf "secretLabels must not set %s: the registrar sets its own, and ACM deletes Secrets carrying its label." $k) -}}
{{- end -}}
{{- end -}}
{{- end }}
