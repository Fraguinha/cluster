{{- define "llm.tag" -}}
{{- if contains ":" (base .) -}}
{{- . -}}
{{- else -}}
{{- printf "%s:latest" . -}}
{{- end -}}
{{- end -}}

{{- define "llm.modelFiles" -}}
{{- if .Values.judge -}}
{{- fail "legacy judge values: configure an Ollama systemone release" -}}
{{- end -}}
{{- if or (eq .Release.Name "llm-judge") (eq .Values.defaultModelMode "systemone") -}}
{{- if ne .Values.defaultModelMode "systemone" -}}
{{- fail "llm-judge requires systemone mode" -}}
{{- end -}}
{{- if ne (len .Values.models) 1 -}}
{{- fail "systemone requires exactly one model" -}}
{{- end -}}
{{- $model := index .Values.models 0 -}}
{{- if or (ne $model.alias .Values.defaultModel) (ne (len ($model.files | default list)) 1) $model.draftFiles -}}
{{- fail "systemone requires one GGUF for the default model and no draft files" -}}
{{- end -}}
{{- if not (hasSuffix ".gguf" (index $model.files 0).name) -}}
{{- fail "systemone requires a GGUF file" -}}
{{- end -}}
{{- end -}}
{{- $files := list -}}
{{- range .Values.models -}}
{{- $files = concat $files .files (.draftFiles | default list) -}}
{{- end -}}
{{- toJson $files -}}
{{- end -}}

{{- define "llm.routes" -}}
{{- $ports := dict -}}
{{- range .Values.instances -}}
{{- $_ := set $ports .name .port -}}
{{- end -}}
{{- $routes := dict -}}
{{- range .Values.models -}}
{{- $_ := set $routes (include "llm.tag" .alias) (get $ports .instance) -}}
{{- end -}}
{{- toJson $routes -}}
{{- end -}}

{{- define "llm.defaultPort" -}}
{{- $instance := "" -}}
{{- range .Values.models -}}
{{- if eq .alias $.Values.defaultModel -}}
{{- $instance = .instance -}}
{{- end -}}
{{- end -}}
{{- range .Values.instances -}}
{{- if eq .name $instance -}}
{{- .port -}}
{{- end -}}
{{- end -}}
{{- end -}}
