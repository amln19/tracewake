mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "313951300823"
    }
  }

  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-east-2a", "us-east-2b"]
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
}

run "complete_plan" {
  command = plan

  variables {
    region                           = "us-east-2"
    public_base_url                  = "https://tracewake.example.com"
    worker_base_url                  = "https://worker.internal.example.com"
    image_tag                        = "0000000000000000000000000000000000000001"
    certificate_arn                  = "arn:aws:acm:us-east-2:313951300823:certificate/00000000-0000-0000-0000-000000000000"
    worker_certificate_arn           = "arn:aws:acm:us-east-2:313951300823:certificate/00000000-0000-0000-0000-000000000001"
    public_rate_limit                = 100
    public_rate_limit_window_seconds = 60
  }

  assert {
    condition     = output.public_base_url == "https://tracewake.example.com"
    error_message = "The public URL must match the configured certificate hostname."
  }

  assert {
    condition     = aws_ecs_service.control_plane.wait_for_steady_state && aws_ecs_service.worker.wait_for_steady_state
    error_message = "Deployment must wait for both services to stabilize."
  }

  assert {
    condition     = aws_s3_bucket_versioning.artifacts.versioning_configuration[0].status == "Enabled"
    error_message = "Artifact identity depends on bucket versioning."
  }

  assert {
    condition     = aws_lb.internal.internal && !aws_lb.public.internal && !aws_db_instance.main.publicly_accessible
    error_message = "Only the tenant load balancer should have a public address."
  }
}

run "reject_plaintext_public_url" {
  command = plan

  variables {
    region                           = "us-east-2"
    image_tag                        = "test"
    certificate_arn                  = "arn:aws:acm:us-east-2:313951300823:certificate/00000000-0000-0000-0000-000000000000"
    worker_certificate_arn           = "arn:aws:acm:us-east-2:313951300823:certificate/00000000-0000-0000-0000-000000000001"
    public_base_url                  = "http://tracewake.example.com"
    public_rate_limit                = 100
    public_rate_limit_window_seconds = 60
  }

  expect_failures = [var.public_base_url]
}
