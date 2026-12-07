import { render } from "@testing-library/react";
import { UnitSettingDisplaySubtext } from "../components/PioreactorCardShared";

test("job subtext renders non-string setting values instead of crashing", () => {
  const { getByText, rerender } = render(<UnitSettingDisplaySubtext subtext={true} />);
  expect(getByText("true")).toBeInTheDocument();

  rerender(<UnitSettingDisplaySubtext subtext={0} />);
  expect(getByText("0")).toBeInTheDocument();

  rerender(<UnitSettingDisplaySubtext subtext="growth_model_on" />);
  expect(getByText("growth model on")).toBeInTheDocument();
});
