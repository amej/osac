package contract

import (
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
)

func findEnvironmentVariable(
	t *testing.T,
	container corev1.Container,
	name string,
) corev1.EnvVar {
	t.Helper()
	for _, env := range container.Env {
		if env.Name == name {
			return env
		}
	}
	t.Fatalf("environment variable %q not found", name)
	return corev1.EnvVar{}
}

func TestHelmVolumeMaxConcurrentReconcilesDefaultAndOverride(t *testing.T) {
	out, err := renderOperatorDeployment(t)
	if err != nil {
		t.Fatalf("helm template failed with default values: %v\noutput:\n%s", err, string(out))
	}
	env := findEnvironmentVariable(t, findManagerContainer(t, parseRenderedDeployment(t, out)),
		"OSAC_VOLUME_MAX_CONCURRENT_RECONCILES")
	if env.Value != "1" {
		t.Fatalf("default OSAC_VOLUME_MAX_CONCURRENT_RECONCILES = %q, want %q", env.Value, "1")
	}

	out, err = renderOperatorDeployment(t, "volumeController.maxConcurrentReconciles=10")
	if err != nil {
		t.Fatalf("helm template failed with worker override: %v\noutput:\n%s", err, string(out))
	}
	env = findEnvironmentVariable(t, findManagerContainer(t, parseRenderedDeployment(t, out)),
		"OSAC_VOLUME_MAX_CONCURRENT_RECONCILES")
	if env.Value != "10" {
		t.Fatalf("overridden OSAC_VOLUME_MAX_CONCURRENT_RECONCILES = %q, want %q", env.Value, "10")
	}
}

func TestHelmVolumeMaxConcurrentReconcilesDefaultsWhenSectionIsMissing(t *testing.T) {
	out, err := renderOperatorDeploymentWithArgs(t, []string{"--set", "volumeController=null"})
	if err != nil {
		t.Fatalf("helm template failed with missing worker section: %v\noutput:\n%s", err, string(out))
	}
	env := findEnvironmentVariable(t, findManagerContainer(t, parseRenderedDeployment(t, out)),
		"OSAC_VOLUME_MAX_CONCURRENT_RECONCILES")
	if env.Value != "1" {
		t.Fatalf("missing section OSAC_VOLUME_MAX_CONCURRENT_RECONCILES = %q, want %q", env.Value, "1")
	}
}

func TestHelmVolumeMaxConcurrentReconcilesRejectsInvalidValues(t *testing.T) {
	tests := []struct {
		name     string
		setValue string
		setFlag  string
	}{
		{name: "empty", setValue: "", setFlag: "--set-string"},
		{name: "below range", setValue: "0", setFlag: "--set"},
		{name: "above range", setValue: "11", setFlag: "--set"},
		{name: "fractional", setValue: "1.5", setFlag: "--set-string"},
		{name: "nonnumeric", setValue: "not-a-number", setFlag: "--set-string"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			renderArgs := []string{test.setFlag, "volumeController.maxConcurrentReconciles=" + test.setValue}
			out, err := renderOperatorDeploymentWithArgs(t, renderArgs)
			if err == nil {
				t.Fatalf("helm unexpectedly accepted invalid value %q", test.setValue)
			}
			errorText := string(out)
			if !strings.Contains(errorText, "/volumeController/maxConcurrentReconciles") &&
				!strings.Contains(errorText, "volumeController.maxConcurrentReconciles") {
				t.Fatalf("helm error does not identify the invalid setting:\n%s", string(out))
			}
		})
	}
}
