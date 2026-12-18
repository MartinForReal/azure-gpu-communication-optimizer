// Package chart exposes the chart's unmodified SKU catalog to the Go build.
package chart

import _ "embed"

//go:embed profiles.json
var catalog string

func Catalog() string { return catalog }
