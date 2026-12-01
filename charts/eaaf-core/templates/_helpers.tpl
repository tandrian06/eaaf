{{- define "eaaf.fullname" -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 45 | trimSuffix "-" -}}
{{- end -}}
{{- define "eaaf.image" -}}
{{- $repository := required "Set the built image repository" .repository -}}
{{- if .digest -}}
{{- printf "%s@%s" $repository .digest -}}
{{- else -}}
{{- printf "%s:%s" $repository (required "Set an immutable image tag or digest" .tag) -}}
{{- end -}}
{{- end -}}
